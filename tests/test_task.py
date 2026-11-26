"""task: анализ → правка по шагам → MR → ответ в тикет; без шагов — только ответ в тикет."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents import task as T
from orchestrator.agents import work as W
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab, FakeJira
from orchestrator.tests._task_patch import patch_task

TICKET = {
    "id": "ADAS-1",
    "summary": "DA departed lane",
    "status": "Need Info",
    "description": "{panel}пусто{panel}",
    "comments": [{"author": "Анастасия", "body": "LMB подменяет правую линию (−2.6 → −1.09 м)"}],
}


def _new_head():
    """W._git: каждый rev-parse — новый sha (как после настоящего коммита)."""
    n = iter(range(10**6))
    return lambda wt, *a: f"sha{next(n)}" if a[:1] == ("rev-parse",) else "sha"


class Oc:
    """analyze → plan; implement → done. Записывает промпты и агентов."""

    def __init__(self, plan, done=True):
        self.plan, self.done, self.runs = plan, done, []

    def run_json(self, prompt, *, cwd, agent=None, resume="", **_):
        self.runs.append({"prompt": prompt, "agent": agent, "resume": resume})
        if agent == "orc-dev":
            if self.done:
                return {"addressed": [{"n": 1, "summary": "сделал"}], "skipped": []}, resume
            return {"addressed": [], "skipped": [{"n": 1, "reason": "нет"}]}, resume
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

    def test_bag_block_only_for_bag_tasks(self):
        """Блок про проезды в плане — только задачам с бэгами; задаче про код — нет (шум для qwen)."""
        oc = Oc({"analysis": "a", "steps": [], "needs": "n", "jira_comment": "c"})
        ctx, _ = self._ctx(oc)
        T.task_one(
            ctx,
            {
                "id": "ADAS-1",
                "key": "ADAS-1",
                "summary": "поправить конфиг",
                "description": "в appware",
                "comments": [],
            },
        )
        self.assertNotIn("bag_find", oc.runs[0]["prompt"])
        self.assertIn("Сборку и прогон тестов шагом не ставь", oc.runs[0]["prompt"])
        oc2 = Oc({"analysis": "a", "steps": [], "needs": "n", "jira_comment": "c"})
        ctx2, _ = self._ctx(oc2)
        T.task_one(
            ctx2,
            {
                "id": "ADAS-2",
                "key": "ADAS-2",
                "summary": "скачок полосы на проезде",
                "description": "бэг 10_32_27",
                "comments": [],
            },
        )
        self.assertIn("bag_find", oc2.runs[0]["prompt"])
        self.assertIn("разбор проездов: на какой сборке", oc2.runs[0]["prompt"])

    def test_analysis_without_steps_only_comments(self):
        oc = Oc(
            {
                "analysis": "скачок правой границы",
                "steps": [],
                "needs": "входы J3 на 10:30:29",
                "jira_comment": "Цепочка: LMB → DA; DA-часть — ADAS-51629.",
            }
        )
        ctx, jira = self._ctx(oc)
        out = T.task_one(ctx, {"id": "ADAS-1"})
        self.assertEqual((out["steps"], out["opened"]), (0, 0))
        self.assertEqual([r["agent"] for r in oc.runs], ["orc-reader"])  # кодер не звался
        self.assertIn("LMB подменяет правую линию", oc.runs[0]["prompt"])  # комментарии в промпте
        self.assertIn("Анастасия", oc.runs[0]["prompt"])
        body = jira.commented[0][1]
        self.assertTrue(body.startswith("*В нынешнем виде задачу не начать — нужно уточнить.*"))
        self.assertIn("Цепочка: LMB → DA; DA-часть — ADAS-51629.", body)
        self.assertIn("*Нужно от владельца:* входы J3 на 10:30:29", body)
        self.assertEqual(self.ledger.get_state("opencode.session.ADAS-1"), "ses_new")

    def test_dry_posts_nothing_and_keeps_ledger(self):
        oc = Oc({"analysis": "a", "steps": [], "needs": "", "jira_comment": "ответ"})
        ctx, jira = self._ctx(oc, dry=True)
        T.task_one(ctx, {"id": "ADAS-1"})
        self.assertEqual(jira.commented, [])
        self.assertIsNone(self.ledger.get_state("opencode.session.ADAS-1"))

    def test_step_goes_to_coder_in_same_session_with_title(self):
        plan = {
            "analysis": "a",
            "jira_comment": "ответ",
            "steps": [
                {"repo": "g/lmb", "title": "не прыгать на соседнюю", "action": "гейт", "test": "скачок −2.6→−1.09"}
            ],
        }
        oc = Oc(plan)
        ctx, jira = self._ctx(oc)
        with (
            patch_task("_checkout", return_value=("/wt", "orc/ADAS-1", "g/lmb!7")),
            patch_task("_git", side_effect=lambda wt, *a: " M a.cpp" if a[0] == "status" else "sha"),
            patch_task("land_check", return_value=""),
            mock.patch.object(W, "push_branch", return_value=True),
            mock.patch.object(W, "git_authurl"),
            mock.patch.object(W, "_git", side_effect=_new_head()),
            patch_task("repo_dir", return_value="lmb"),
        ):
            out = T.task_one(ctx, {"id": "ADAS-1"})
        dev = oc.runs[1]
        self.assertEqual((dev["agent"], dev["resume"]), ("orc-dev", "ses_new"))
        self.assertIn("#1 (1.1) [lmb/, ветка orc/ADAS-1] гейт | Тест: скачок −2.6→−1.09", dev["prompt"])
        self.assertEqual(out["opened"], 1)
        self.assertIn("- g/lmb!7 — не прыгать на соседнюю", jira.commented[0][1])

    def test_key_in_model_title_not_doubled(self):
        """Модель начинает заголовок с ключа — в коммите/MR ключ один раз («ADAS-1: ADAS-1: …» — было)."""
        plan = {
            "analysis": "a",
            "jira_comment": "ответ",
            "steps": [{"repo": "g/lmb", "title": "ADAS-1: бамп пакета", "action": "бамп", "test": ""}],
        }
        ctx, _ = self._ctx(Oc(plan))
        with (
            patch_task("_checkout", return_value=("/wt", "orc/ADAS-1", "")),
            patch_task("_git", side_effect=lambda wt, *a: " M a.cpp" if a[0] == "status" else "sha"),
            patch_task("land_check", return_value=""),
            mock.patch.object(T.work, "push_branch_mr", return_value=("pushed", "g/lmb!8")) as push,
            patch_task("repo_dir", return_value="lmb"),
        ):
            T.task_one(ctx, {"id": "ADAS-1"})
        self.assertEqual(push.call_args[0][4], "ADAS-1: бамп пакета")
        self.assertEqual(push.call_args[1]["mr_title"], "ADAS-1: бамп пакета")

    def test_repoless_steps_go_to_coder_in_neighbour_repo(self):
        """ADAS-54796: repo только у первого шага — доки (шаги 2, 3) тоже уходят кодеру, в ту же репу."""
        plan = {
            "analysis": "a",
            "jira_comment": "ответ",
            "type": "feature",
            "steps": [
                {"repo": "g/aw", "title": "пример", "action": "main.cpp", "test": ""},
                {"repo": "", "title": "", "action": "docs/tutorials/18.md", "test": ""},
                {"repo": "", "title": "", "action": "docs/user-guide/pm.md", "test": ""},
            ],
        }
        oc = Oc(plan)
        ctx, _ = self._ctx(oc)
        with (
            patch_task("_checkout", return_value=("/wt", "orc/ADAS-1", "")),
            patch_task("_git", return_value=""),
            patch_task("repo_dir", return_value="aw"),
        ):
            T.task_one(ctx, {"id": "ADAS-1"})
        dev = oc.runs[1]["prompt"]
        self.assertIn("docs/tutorials/18.md", dev)
        self.assertIn("docs/user-guide/pm.md", dev)

    def test_step_not_done_is_reported_not_pushed(self):
        plan = {
            "analysis": "a",
            "jira_comment": "",
            "steps": [{"repo": "g/lmb", "title": "t", "action": "x", "test": ""}],
        }
        ctx, jira = self._ctx(Oc(plan, done=False))
        with (
            patch_task("_checkout", return_value=("/wt", "b", "")),
            patch_task("_git", return_value=""),
            patch_task("repo_dir", return_value="lmb"),
            mock.patch.object(W, "push_branch") as push,
        ):
            out = T.task_one(ctx, {"id": "ADAS-1"})
        push.assert_not_called()
        self.assertEqual(out["details"][0]["status"], "пропущен: нет")
        self.assertEqual(jira.commented, [])  # пустой ответ модели — в тикет ничего

    def test_one_coder_turn_for_all_steps_one_mr_per_repo(self):
        plan = {
            "analysis": "a",
            "jira_comment": "ответ",
            "steps": [
                {"repo": "g/lmb", "title": "t1", "action": "a1", "test": ""},
                {"repo": "g/lmb", "title": "t2", "action": "a2", "test": ""},
                {"repo": "g/soc", "title": "t3", "action": "a3", "test": ""},
            ],
        }
        oc = Oc(plan)
        oc.run_json_orig = oc.run_json

        def rj(prompt, **kw):
            if kw.get("agent") == "orc-dev":
                oc.runs.append({"prompt": prompt, "agent": "orc-dev", "resume": kw.get("resume")})
                return {
                    "addressed": [{"n": 1, "summary": "s1"}, {"n": 2, "summary": "s2"}],
                    "skipped": [{"n": 3, "reason": "нет поля в спеке"}],
                }, kw.get("resume")
            return oc.run_json_orig(prompt, **kw)

        oc.run_json = rj
        ctx, jira = self._ctx(oc)
        gl = ctx.services.gitlab
        gl.create_mr = mock.Mock(return_value="g/lmb!9")
        co = {"g/lmb": ("/lmb", "orc/ADAS-1", ""), "g/soc": ("/soc", "orc/ADAS-1", "")}
        with (
            patch_task("_checkout", side_effect=lambda c, k, r, b="", n="": co[r]),
            patch_task("_git", side_effect=lambda wt, *a: " M a.cpp" if a[0] == "status" else "sha"),
            patch_task("land_check", return_value=""),
            mock.patch.object(W, "push_branch", return_value=True) as push,
            mock.patch.object(W, "called_tool", return_value=True),  # кодер собирал сам — без хода «собери»
            mock.patch.object(W, "git_authurl"),
            mock.patch.object(W, "_git", side_effect=_new_head()),
            patch_task("repo_dir", side_effect=lambda c, wt: wt.strip("/")),
            mock.patch.object(gl, "default_branch", return_value="master", create=True),
        ):
            out = T.task_one(ctx, {"id": "ADAS-1"})
        # один ход правки + пересказ по фактам (g/soc пропущен — черновик переписывается без него)
        # итог в тикет — reader в чистой сессии (аудит сессий 21.11: история задачи пересказу не нужна)
        self.assertEqual([r["agent"] for r in oc.runs], ["orc-reader", "orc-dev", "orc-reader"])
        self.assertIn("Правки приземлены", oc.runs[2]["prompt"])
        self.assertIn("g/soc", oc.runs[2]["prompt"])
        self.assertIn("#3 (2.1) [soc/, ветка orc/ADAS-1] a3", oc.runs[1]["prompt"])
        self.assertEqual(push.call_count, 1)  # g/soc — всё пропущено, не пушим
        self.assertEqual(gl.create_mr.call_count, 1)  # два шага в g/lmb — один MR
        self.assertEqual(gl.create_mr.call_args[0][3], "ADAS-1: DA departed lane")  # >1 шага — summary
        st = [r["status"] for r in out["details"]]
        self.assertEqual(st, ["запушено", "запушено", "пропущен: нет поля в спеке"])


class Seq:
    """Ответы по очереди (план, решение, доводка…); пишет промпты, агентов, resume."""

    def __init__(self, *answers):
        self.answers, self.runs = list(answers), []

    def run_json(self, prompt, *, cwd, agent=None, resume="", **_):
        self.runs.append({"prompt": prompt, "agent": agent, "resume": resume})
        return self.answers.pop(0), resume or "ses_new"

    def dump_session(self, *a):
        return ""


PLAN = {
    "type": "analysis",
    "deliverable": "вердикт в Jira",
    "context": {"сборка 10_32_27": "AW (PlanningMode есть)", "окно DA": "10:33:00–25"},
    "steps": [
        {"n": 1, "do": "руль в окнах DA", "done_when": "таблица"},
        {"n": 2, "do": "CPU потоков", "done_when": "таблица CPU"},
    ],
    "needs": "",
}


class TestTaskPlanSolve(unittest.TestCase):
    setUp, _ctx = TestTask.setUp, TestTask._ctx

    def test_analysis_plan_then_solve_in_same_session(self):
        oc = Seq(
            PLAN,
            {
                "steps": [
                    {"n": 1, "result": "размах 1.6°", "evidence": "10_32_27 10:33"},
                    {"n": 2, "result": "A72 87%", "evidence": "LinuxStats 10:33"},
                ],
                "verdict": "H2",
                "jira_comment": "Вывод: H2",
            },
        )
        ctx, jira = self._ctx(oc)
        out = T.task_one(ctx, {"id": "ADAS-1"})
        self.assertEqual([r["agent"] for r in oc.runs], ["orc-reader", "orc-reader"])
        self.assertEqual(oc.runs[1]["resume"], "ses_new")  # решение — та же сессия
        self.assertIn("- окно DA: 10:33:00–25", oc.runs[1]["prompt"])  # факты плана в ходе решения
        self.assertIn("#2 CPU потоков — готово, когда: таблица CPU", oc.runs[1]["prompt"])
        self.assertEqual((out["type"], out["verdict"]), ("analysis", "H2"))
        self.assertEqual(jira.commented, [("ADAS-1", "Вывод: H2")])

    def test_chat_request_reaches_plan_as_latest_comment(self):
        """«тег выпустил — продолжай» из MM: в план — последним комментарием, а не теряется."""
        oc = Seq(
            PLAN,
            {
                "steps": [{"n": 1, "result": "r", "evidence": "e"}, {"n": 2, "result": "r", "evidence": "e"}],
                "verdict": "v",
                "jira_comment": "c",
            },
        )
        ctx, _ = self._ctx(oc)
        T.task_one(ctx, {"id": "ADAS-1", "request": "155 смержен, тег 1.26.5, продолжай"})
        plan = oc.runs[0]["prompt"]
        self.assertIn("--- владелец задачи (Mattermost, сейчас):\n155 смержен, тег 1.26.5, продолжай", plan)

    def test_unclosed_step_nudged_once_then_reported(self):
        solve = {
            "steps": [{"n": 1, "result": "размах 1.6°", "evidence": "10_32_27"}],
            "verdict": "H2",
            "jira_comment": "Вывод: H2",
        }
        oc = Seq(PLAN, solve, {"steps": [{"n": 2, "result": "посчитал", "evidence": ""}]})
        ctx, jira = self._ctx(oc)
        T.task_one(ctx, {"id": "ADAS-1"})
        self.assertEqual(len(oc.runs), 3)  # план, решение, одна доводка
        self.assertIn("Шаги #2 не закрыты", oc.runs[2]["prompt"])
        self.assertIn("Не сделано: шаг 2 — CPU потоков", jira.commented[0][1])

    def test_nudge_closes_step(self):
        solve = {"steps": [{"n": 1, "result": "r", "evidence": "e"}], "verdict": "v", "jira_comment": "c"}
        oc = Seq(
            PLAN, solve, {"steps": [{"n": 2, "result": "A72 87%", "evidence": "LinuxStats"}], "jira_comment": "c2"}
        )
        ctx, jira = self._ctx(oc)
        T.task_one(ctx, {"id": "ADAS-1"})
        self.assertEqual(jira.commented, [("ADAS-1", "c2")])

    def test_plan_saved_to_ledger_live(self):
        oc = Seq(
            PLAN,
            {
                "steps": [{"n": 1, "result": "r", "evidence": "e"}, {"n": 2, "result": "r", "evidence": "e"}],
                "verdict": "v",
                "jira_comment": "c",
            },
        )
        ctx, _ = self._ctx(oc)
        T.task_one(ctx, {"id": "ADAS-1"})
        import json

        saved = json.loads(self.ledger.get_state("task.ADAS-1.plan"))
        self.assertEqual((saved["type"], len(saved["steps"]), saved["verdict"]), ("analysis", 2, "v"))


class TestPrefetch(unittest.TestCase):
    def test_bags_from_ticket_prefetched_in_parallel(self):
        tk = {
            "key": "ADAS-9",
            "summary": "x",
            "description": "До: BAG_2026_11_10_08_20_29, BAG_2026_11_10_08_40_29",
            "comments": [{"body": "После BAG_2026_11_10_11_04_49"}],
        }
        ctx = Context(Settings({}), SimpleNamespace(), None, Logger(quiet=True))
        fetched = []
        with mock.patch("orchestrator.services.bags.BagStore.fetch", side_effect=lambda b, t: fetched.append(b)):
            done = T._prefetch_bags(ctx, tk)
        self.assertEqual(
            sorted(fetched), ["BAG_2026_11_10_08_20_29", "BAG_2026_11_10_08_40_29", "BAG_2026_11_10_11_04_49"]
        )
        self.assertEqual(len(done), 3)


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


class TestJiraCommentFacts(unittest.TestCase):
    """ADAS-52713: текст модели утверждал DA-часть, а navigation была красной; !182 повторялся 5 раз."""

    def test_missed_repos_listed_and_mrs_once(self):
        steps = [
            {"n": 1, "repo": "adas/adas-spec", "action": "поле"},
            {"n": 2, "repo": "x/lmb", "action": "a"},
            {"n": 3, "repo": "x/lmb", "action": "b"},
            {"n": 4, "repo": "x/navigation", "action": "DA читает"},
        ]
        results = [
            dict(steps[0], status="запушено", mr="adas/adas-spec!159", title="поле"),
            dict(steps[1], status="запушено", mr="x/lmb!182", title="lmb"),
            dict(steps[2], status="запушено", mr="x/lmb!182", title="lmb"),
            dict(steps[3], status="сборка красная — не пушу", title="nav"),
        ]
        body = T.jira_comment(
            {"jira_comment": "Сделано всё, DA читает host_lane.valid.", "steps": steps, "needs": ""}, results
        )
        self.assertEqual(body.count("x/lmb!182"), 1)
        self.assertIn("*Не сделано (в MR не попало):*", body)
        self.assertIn("navigation: 3.1 — сборка красная — не пушу", body)
        self.assertNotIn("adas-spec:", body.split("MR:")[0])


class TestTaskReviewUnlanded(unittest.TestCase):
    def test_plan_repo_without_mr_is_a_gap(self):
        from orchestrator.agents.care.tickets import task_review as TR
        import json as _j

        led = Ledger(":memory:")
        led.set_state(
            "task.ADAS-1.plan",
            _j.dumps(
                {
                    "steps": [
                        {"repo": "adas/adas-spec"},
                        {"repo": "x/lmb"},
                        {"repo": "x/lmb"},
                        {"repo": "x/navigation"},
                        {},
                    ]
                }
            ),
        )
        ctx = SimpleNamespace(ledger=led)
        gaps = TR.unlanded(ctx, "ADAS-1", [{"id": "adas/adas-spec!159"}, {"id": "x/lmb!182"}])
        self.assertEqual(len(gaps), 1)
        self.assertIn("x/navigation", gaps[0]["missing"])
        self.assertEqual(gaps[0]["mr"], "")


class TestOverlaps(unittest.TestCase):
    def test_plan_files_changed_by_my_open_mr(self):
        gl = SimpleNamespace(
            open_mrs=lambda: [
                {"id": "x/lmb!150", "title": "ADAS-52774: horizon", "branch": "fix/ADAS-52774", "mine": True},
                {"id": "x/lmb!7", "title": "ADAS-1: this task", "branch": "orc/ADAS-1", "mine": True},
                {"id": "x/nav!3", "title": "other", "branch": "b", "mine": True},
            ],
            changed_files=lambda mid: {
                "x/lmb!150": ["cpp/node/src/convert.cpp", "docs/a.md"],
                "x/lmb!7": ["cpp/node/src/convert.cpp"],
                "x/nav!3": ["cpp/node/src/convert.cpp"],
            }[mid],
        )
        ctx = SimpleNamespace(services=SimpleNamespace(gitlab=gl))
        steps = [
            {
                "repo": "x/lmb",
                "action": "cpp/node/src/convert.cpp LocalMapToPod(): заполнять host_lane",
                "items": ["cpp/node/src/node.cpp Process()"],
            }
        ]
        out = T.overlaps(ctx, "ADAS-1", steps)
        self.assertEqual(len(out), 1)
        self.assertIn("x/lmb!150", out[0])
        self.assertIn("cpp/node/src/convert.cpp", out[0])
        self.assertEqual(T.overlaps(ctx, "ADAS-1", steps, {"x/lmb": {"id": "x/lmb!150"}}), [])  # база цепочки


class TestForeignRecent(unittest.TestCase):
    def test_only_recent_commits_not_pushed_by_daemon(self):
        import datetime as dt

        now = dt.datetime.now(dt.timezone.utc)
        iso = lambda h: (now - dt.timedelta(hours=h)).isoformat().replace("+00:00", "Z")  # noqa: E731
        rows = [
            {"id": "a" * 40, "committed_date": iso(0.2), "author_name": "Человек", "title": "fix"},
            {"id": "b" * 40, "committed_date": iso(0.5), "author_name": "orchestrator", "title": "own"},
            {"id": "c" * 40, "committed_date": iso(5), "author_name": "Старый", "title": "old"},
        ]
        led = Ledger(":memory:")
        ctx = SimpleNamespace(
            ledger=led,
            dry_run=False,
            services=SimpleNamespace(gitlab=SimpleNamespace(cli=SimpleNamespace(json=lambda *a, **k: rows))),
        )
        W.remember_push(ctx, "b" * 40)
        out = W.foreign_recent(ctx, {"id": "g/replay!70"})
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].startswith("aaaaaaaa:Человек"))


class TestRedBuildFixTurn(unittest.TestCase):
    def _run(self, checks):
        results = [{"repo": "x/nav", "title": "t", "action": "a", "n": 1}]
        ctx = SimpleNamespace(
            dry_run=False, settings=Settings({}), log=Logger("t"), run_id="r", ledger=Ledger(":memory:")
        )
        fixed = []
        with (
            patch_task("land_check", side_effect=checks),
            patch_task("_git", return_value=" M a.cpp"),
            patch_task("_discard"),
            patch_task("dry_patch"),
            patch_task("tracedir", return_value="/tmp"),
            patch_task("mr_body", return_value=""),
            mock.patch.object(W, "push_branch_mr", return_value=("pushed", "x/nav!5")) as push,
        ):
            T._land(
                ctx,
                "ADAS-1",
                {},
                "x/nav",
                "/wt",
                "b",
                "",
                results,
                {1: "s"},
                {},
                fix=lambda repo, wt, why: fixed.append(why),
            )
        return results[0], fixed, push

    def test_fixed_after_one_turn_is_pushed(self):
        r, fixed, push = self._run(["сборка красная — упали тесты: da_node_aw_test", ""])
        self.assertEqual(len(fixed), 1)
        push.assert_called_once()
        self.assertEqual(r["status"], "запушено")

    def test_still_red_goes_to_human_with_patch(self):
        r, fixed, push = self._run(["сборка красная — упали тесты: a", "сборка красная — упали тесты: a"])
        push.assert_not_called()
        self.assertIn("после хода починки", r["status"])
        self.assertIn("патч правки", r["status"])

    def test_excerpt_keeps_failed_gtest_block(self):
        log = (
            "noise\n[ RUN      ] A.ok\n[       OK ] A.ok\n[ RUN      ] B.bad\nx.cpp:3: Failure\nExpected: 1\n"
            "[  FAILED  ] B.bad (1 ms)\nThe following tests FAILED:\n\t 41 - da_node_aw_test (Failed)\n"
        )
        ex = T.red_excerpt(log)
        self.assertIn("[ RUN      ] B.bad", ex)
        self.assertNotIn("A.ok", ex)
        self.assertIn("da_node_aw_test (Failed)", ex)


class TestOwnLastComment(unittest.TestCase):
    def _ctx(self, comments):
        return SimpleNamespace(services=SimpleNamespace(jira=SimpleNamespace(comments_full=lambda k: comments)))

    def test_ours_last_is_updated_otherwise_new(self):
        ours = {"id": "7", "body": "итог\n\n🤖 _Ответ подготовлен: ИИ-ассистент задачи · AI-generated_"}
        human = {"id": "8", "body": "а что с DA?"}
        self.assertEqual(T.own_last_comment(self._ctx([human, ours]), "A"), "7")
        self.assertEqual(T.own_last_comment(self._ctx([ours, human]), "A"), "")
        self.assertEqual(T.own_last_comment(self._ctx([]), "A"), "")


if __name__ == "__main__":
    unittest.main()


class TestEmptyPlanAndThread(unittest.TestCase):
    def test_empty_plan_is_error_not_no_steps(self):
        from types import SimpleNamespace
        from unittest import mock
        from orchestrator.agents import task as T

        ctx = SimpleNamespace(
            settings=SimpleNamespace(get=lambda k, d=None: d), log=SimpleNamespace(info=lambda *a: None)
        )
        with (
            patch_task("_turn", return_value=({}, "ses")),
            patch_task("_runbook_index", return_value=""),
            patch_task("workspace", return_value="/tmp"),
            mock.patch.object(T.prompts, "render", return_value="p"),
            mock.patch.object(T.prompts, "tools_note", return_value=""),
        ):
            with self.assertRaises(RuntimeError):
                T.plan_turn(ctx, {"key": "ADAS-1", "summary": "", "description": "", "comments": []}, "ses", None)

    def test_owner_clarification_in_thread_reaches_task(self):
        from types import SimpleNamespace
        from orchestrator.agents.inbox import mm as MM
        from orchestrator.core.settings import Settings

        posts = [
            {"post_id": "q", "author": "me", "at": 1, "text": "@qwen сделай ADAS-1"},
            {
                "post_id": "a",
                "author": "me",
                "at": 2,
                "text": "взял … 🤖 Ответ подготовлен: ИИ-ассистент (чат) · AI-generated",
            },
            {"post_id": "u", "author": "me", "at": 3, "text": "переводим tsr/tlr на контейнер"},
            {"post_id": "x", "author": "ivan", "at": 4, "text": "а я против"},
        ]
        mm = SimpleNamespace(thread=lambda r: posts, me=lambda: SimpleNamespace(username="me"))
        ctx = SimpleNamespace(settings=Settings({}), services=SimpleNamespace(mattermost=mm))
        out = MM._request_with_thread(ctx, {"post_id": "q", "root_id": "q", "text": "@qwen сделай ADAS-1"})
        self.assertIn("переводим tsr/tlr на контейнер", out)
        self.assertNotIn("взял", out)
        self.assertNotIn("против", out)


class TestFinishNow(unittest.TestCase):
    def test_interrupted_turn_gets_finish_now(self):
        from types import SimpleNamespace
        from unittest import mock
        from orchestrator.agents import task as T

        calls = []

        def run_json(prompt, **kw):
            calls.append((prompt, kw.get("resume"), os.path.basename(kw.get("stream_path", ""))))
            return ({}, "ses_1") if len(calls) == 1 else ({"steps": [], "needs": "x"}, "ses_1")

        ctx = SimpleNamespace(log=SimpleNamespace(info=lambda *a: None), dry_run=False, run_id="r",
                              ledger=SimpleNamespace(path="/tmp/l.sqlite3"))
        with mock.patch.object(T.work, "workspace", return_value="/tmp"), \
                mock.patch.object(T.work.prompts, "text", return_value="ИТОГ"):
            data, sid = T._turn(ctx, "план", sid="", agent="r", tag="plan", eng=SimpleNamespace(run_json=run_json))
        self.assertEqual(data, {"steps": [], "needs": "x"})
        self.assertEqual(calls[1][:2], ("ИТОГ", "ses_1"))
        self.assertIn("plan-finish", calls[1][2])


class TestMrBody(unittest.TestCase):
    """Описание MR задачи — итоги, а не план (adas/replay!67: «нейрослоп» из шагов плана и анализа)."""

    def test_summary_skipped_checked_no_plan_dump(self):
        res = [
            {
                "title": "t1",
                "action": "src/a.cpp:143: вставить …",
                "test": "сборка",
                "summary": "добавлены маршруты LocalMap",
            },
            {"title": "шаг 6", "action": "#if 0 …", "test": "", "status": "пропущен: master уже на appware 2.7"},
        ]
        body = T.mr_body("ADAS-1", res, [1, 2], [1])
        self.assertIn("- добавлены маршруты LocalMap", body)
        self.assertIn("шаг 6 — master уже на appware 2.7", body)
        self.assertIn("**Как проверено**", body)
        self.assertNotIn("Тест:", body)
        self.assertNotIn("src/a.cpp:143", body)
        self.assertTrue(body.rstrip().endswith("/browse/ADAS-1"))


    def test_notes_section_before_checked(self):
        res = [{"title": "t1", "action": "a", "summary": "BufferCast: nullopt при неудачном разборе"}]
        body = T.mr_body("ADAS-1", res, [1], [1], notes="**Изменённое поведение**\nбитый payload не доставляется")
        self.assertLess(body.index("**Изменённое поведение**"), body.index("**Как проверено**"))
        self.assertNotIn("Изменённое", T.mr_body("ADAS-1", res, [1], [1]))


class TestMergeReport(unittest.TestCase):
    """27.11 appware!385: отчёт «собери и почини» заменял отчёт правки — в описание MR ушёл процесс починки."""

    def test_fix_turn_keeps_code_summaries(self):
        from orchestrator.agents.task.land import merge_report

        first = {
            "addressed": [{"n": 1, "summary": "base_types.h: проверка ParseFromString"}, {"n": 2, "summary": "тест"}],
            "mr_notes": "**Изменённое поведение** …",
            "jira_comment": "исправлено в BufferCast",
        }
        again = {
            "addressed": [{"n": 1, "summary": "после первой красной сборки исправлен баг теста"},
                          {"n": 3, "summary": "добавил кейс IPC_ZMQ"}],
            "skipped": [{"n": 2, "reason": "тест не собрать без брокера"}],
            "jira_comment": "",
        }
        out = merge_report(first, again)
        self.assertEqual({x["n"]: x["summary"] for x in out["addressed"]},
                         {1: "base_types.h: проверка ParseFromString", 3: "добавил кейс IPC_ZMQ"})
        self.assertEqual(out["skipped"], [{"n": 2, "reason": "тест не собрать без брокера"}])
        self.assertEqual(out["mr_notes"], "**Изменённое поведение** …")
        self.assertEqual(out["jira_comment"], "исправлено в BufferCast")
        self.assertIs(merge_report(first, {}), first)  # починка без отчёта — отчёт правки как был


class TestOpenMrsBlock(unittest.TestCase):
    """План видит мои невлитые MR (кроме MR самой задачи): ADAS-54818 пересоздавал build_with.sh из replay!68."""

    def test_lists_other_mrs_with_files(self):
        from types import SimpleNamespace
        from orchestrator.core.context import Logger

        mrs = [
            {
                "id": "g/replay!68",
                "title": "ADAS-54816: build_with",
                "branch": "orc/ADAS-54816",
                "target": "master",
                "mine": True,
            },
            {
                "id": "g/replay!70",
                "title": "ADAS-54818: tap",
                "branch": "orc/ADAS-54818",
                "target": "master",
                "mine": True,
            },
            {"id": "g/x!1", "title": "чужой", "branch": "b", "target": "master", "mine": False},
        ]
        gl = SimpleNamespace(
            open_mrs=lambda: mrs, changed_files=lambda mid: ["scripts/build_with.sh", "scripts/pin_requires.py"]
        )
        ctx = SimpleNamespace(services=SimpleNamespace(gitlab=gl), log=Logger(quiet=True))
        out = T.open_mrs_block(ctx, "ADAS-54818")
        self.assertIn(
            "g/replay!68 «ADAS-54816: build_with» (ветка orc/ADAS-54816 → master): scripts/build_with.sh", out
        )
        self.assertNotIn("!70", out)  # MR самой задачи — у чекаута
        self.assertNotIn("чужой", out)


class TestStackedChain(unittest.TestCase):
    """Цепочка задач: ветка поверх ветки открытого MR, MR задачи — в неё (ADAS-54815 → 54817)."""

    def _ctx(self, mrs):
        from types import SimpleNamespace
        from orchestrator.core.context import Logger

        gl = SimpleNamespace(
            get_mr=lambda ref: mrs.get(ref), default_branch=lambda r: "master", mrs_for_ticket=lambda k, r: []
        )
        return SimpleNamespace(services=SimpleNamespace(gitlab=gl), log=Logger(quiet=True), settings=None), gl

    def test_stack_base_valid_and_rejected(self):
        mrs = {
            "g/replay!67": {
                "id": "g/replay!67",
                "project": "g/replay",
                "branch": "orc/ADAS-54815",
                "mine": True,
                "web_url": "https://g/67",
            },
            "g/other!1": {"id": "g/other!1", "project": "g/other", "branch": "x", "mine": True},
        }
        ctx, _ = self._ctx(mrs)
        steps = [{"repo": "g/replay", "base": "g/replay!67"}]
        self.assertEqual(T.stack_base(ctx, "g/replay", steps)["branch"], "orc/ADAS-54815")
        self.assertEqual(T.stack_base(ctx, "g/replay", [{"repo": "g/replay", "base": "g/other!1"}]), {})  # другая репа
        self.assertEqual(T.stack_base(ctx, "g/replay", [{"repo": "g/replay"}]), {})

    def test_checkout_from_base_branch(self):
        ctx, _ = self._ctx({})
        with patch_task("fresh_worktree", return_value="/wt") as fw:
            wt, branch, mr = T._checkout(ctx, "ADAS-54817", "g/replay", "orc/ADAS-54815")
        self.assertEqual(fw.call_args[0][3], "orc/ADAS-54815")
        self.assertEqual((wt, branch, mr), ("/wt", "orc/ADAS-54817", ""))

    def test_mr_targets_base_and_body_says_so(self):
        from types import SimpleNamespace

        created = {}
        gl = SimpleNamespace(
            create_mr=lambda repo, src, tgt, title, body: created.update(tgt=tgt) or "g/replay!70",
            default_branch=lambda r: "master",
        )
        ctx = SimpleNamespace(
            services=SimpleNamespace(gitlab=gl),
            log=SimpleNamespace(info=lambda *a: None),
            effect=lambda action, target, fn, **kw: fn(),
            dry_run=False,
        )
        with (
            mock.patch.object(W, "stage_all"),
            mock.patch.object(W, "_git", side_effect=_new_head()),
            mock.patch.object(W, "push_branch", return_value=True),
            mock.patch.object(W, "git_authurl"),
        ):
            how, mr = W.push_branch_mr(ctx, "g/replay", "/wt", "orc/ADAS-54817", "m", ref="r", target="orc/ADAS-54815")
        self.assertEqual((how, created["tgt"]), ("pushed", "orc/ADAS-54815"))
        body = T.mr_body(
            "ADAS-54817", [{"action": "a", "summary": "s"}], [1], [1], {"id": "g/replay!67", "web_url": "https://g/67"}
        )
        self.assertIn("**Поверх replay!67**", body)


class CheckoutNewMrAndHold(unittest.TestCase):
    def _ctx(self, mrs, held=False):
        import json as _json
        import tempfile as _tf
        from types import SimpleNamespace as NS

        from orchestrator.core.ledger import Ledger

        led = Ledger(os.path.join(_tf.mkdtemp(prefix="co_"), "l.sqlite3"))
        if held:
            led.set_state(f"mr.hold.{mrs[0]['id']}", _json.dumps({"thread": "", "why": "план Б"}))
        gl = NS(mrs_for_ticket=lambda k, r: mrs, default_branch=lambda r: "master")
        return NS(services=NS(gitlab=gl), ledger=led, settings={}, log=NS(info=lambda *a: None), dry_run=False)

    def test_paused_mr_is_not_touched(self):
        ctx = self._ctx([{"id": "g/aw!376", "branch": "legacy", "mine": True, "state": "opened"}], held=True)
        self.assertEqual(T._checkout(ctx, "ADAS-1", "g/aw"), (None, "", "hold:g/aw!376"))

    def test_new_mr_ignores_open_task_mr(self):
        ctx = self._ctx([{"id": "g/aw!376", "branch": "legacy", "mine": True, "state": "opened"}])
        with patch_task("fresh_worktree", return_value="/wt") as fw:
            wt, branch, ref = T._checkout(ctx, "ADAS-1", "g/aw", "", "ContentEquals в TypedPublisher")
        self.assertEqual((wt, ref), ("/wt", ""))
        self.assertTrue(branch.startswith("orc/ADAS-1-contentequals"))
        self.assertEqual(fw.call_args[0][3], "master")

    def test_separate_mr_does_not_take_task_edits(self):
        """27.11 (ревью): GitLab отдаёт новые MR первыми — правка задачи идёт в MR задачи, а не в отдельный."""
        ctx = self._ctx([
            {"id": "g/aw!390", "branch": "orc/ADAS-1-contentequals", "mine": True, "state": "opened"},
            {"id": "g/aw!376", "branch": "orc/ADAS-1", "mine": True, "state": "opened"},
        ])
        with patch_task("ensure_repo", return_value="/wt"):
            self.assertEqual(T._checkout(ctx, "ADAS-1", "g/aw"), ("/wt", "orc/ADAS-1", "g/aw!376"))

    def test_repeated_new_mr_reuses_its_mr(self):
        """27.11 (ревью): повторный new_mr — в свой же MR (раньше checkout -B от базы, push отклонялся)."""
        ctx = self._ctx([
            {"id": "g/aw!390", "branch": "orc/ADAS-1-contentequals", "mine": True, "state": "opened"},
            {"id": "g/aw!376", "branch": "orc/ADAS-1", "mine": True, "state": "opened"},
        ])
        with patch_task("ensure_repo", return_value="/wt"), patch_task("fresh_worktree") as fw:
            got = T._checkout(ctx, "ADAS-1", "g/aw", "", "ContentEquals")
        self.assertEqual(got, ("/wt", "orc/ADAS-1-contentequals", "g/aw!390"))
        fw.assert_not_called()

    def test_new_mr_keeps_stack_base(self):
        """27.11 ADAS-55590: base rc!1 + new_mr — ветка поверх orc/ADAS-55566, не от пустого master."""
        ctx = self._ctx([])
        with patch_task("fresh_worktree", return_value="/wt") as fw:
            T._checkout(ctx, "ADAS-2", "g/rc", "orc/ADAS-55566", "IVI POD")
        self.assertEqual(fw.call_args[0][3], "orc/ADAS-55566")


class TestBuildFirst(unittest.TestCase):
    """25.11 (ревью сессий ADAS-55515): dev отчитался о правке без build_check — тот же ход «собери и почини»."""

    def test_called_tool_direct_and_via_execute(self):
        import json

        d = tempfile.mkdtemp()
        p = os.path.join(d, "s.jsonl")

        def write(*parts):
            with open(p, "w") as f:
                for part in parts:
                    f.write(json.dumps({"type": "tool_use", "part": part}) + "\n")

        write({"tool": "execute", "state": {"input": {"code": "print(Object.keys(tools.orcgitlab))  // build_check"}}})
        self.assertFalse(W.called_tool(p, "build_check"))  # упоминание в списке — не вызов
        write({"tool": "execute", "state": {"input": {"code": "await tools.orcgitlab.build_check({path: '/x'})"}}})
        self.assertTrue(W.called_tool(p, "build_check"))
        write({"tool": "orcgitlab_build_check", "state": {"input": {}}})
        self.assertTrue(W.called_tool(p, "build_check"))
        self.assertFalse(W.called_tool(os.path.join(d, "none.jsonl"), "build_check"))

    def _run(self, built):
        plan = {"analysis": "a", "jira_comment": "ответ", "steps": [{"repo": "g/lmb", "title": "t", "action": "a"}]}
        oc = Oc(plan)
        tmp = tempfile.mkdtemp(prefix="task_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        ctx = Context(
            Settings({"workspace": tmp, "checkouts": {"g/lmb": os.path.join(tmp, "lmb")}}),
            SimpleNamespace(opencode=oc, gitlab=FakeGitlab([]), git=None, jira=FakeJira([TICKET])),
            Ledger(os.path.join(tmp, "var", "ledger.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
        )
        with (
            patch_task("_checkout", return_value=("/wt", "orc/ADAS-1", "g/lmb!7")),
            patch_task("_git", side_effect=lambda wt, *a: " M a.cpp" if a[0] == "status" else "sha"),
            patch_task("land_check", return_value=""),
            mock.patch.object(W, "push_branch", return_value=True),
            mock.patch.object(W, "called_tool", return_value=built),
            mock.patch.object(W, "git_authurl"),
            mock.patch.object(W, "_git", side_effect=_new_head()),
            patch_task("repo_dir", return_value="lmb"),
        ):
            T.task_one(ctx, {"id": "ADAS-1"})
        return [r for r in oc.runs if r["agent"] == "orc-dev"]

    def test_no_build_check_gets_one_build_turn(self):
        dev = self._run(built=False)
        self.assertEqual(len(dev), 2)
        self.assertIn("ни разу не вызвал build_check", dev[1]["prompt"])

    def test_built_in_turn_no_extra_turn(self):
        self.assertEqual(len(self._run(built=True)), 1)

    def test_failed_push_keeps_patch(self):
        """27.11 (ревью): push отклонён — патч правки остаётся и указан в статусе (продолжение кладёт его без модели)."""
        plan = {"analysis": "a", "jira_comment": "ответ", "steps": [{"repo": "g/lmb", "title": "t", "action": "a"}]}
        oc = Oc(plan)
        tmp = tempfile.mkdtemp(prefix="task_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        ctx = Context(
            Settings({"workspace": tmp, "checkouts": {"g/lmb": os.path.join(tmp, "lmb")}}),
            SimpleNamespace(opencode=oc, gitlab=FakeGitlab([]), git=None, jira=FakeJira([TICKET])),
            Ledger(os.path.join(tmp, "var", "ledger.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
        )

        def save(wt, dest):
            with open(dest, "w") as f:
                f.write("diff")

        with (
            patch_task("_checkout", return_value=("/wt", "orc/ADAS-1", "g/lmb!7")),
            patch_task("_git", side_effect=lambda wt, *a: " M a.cpp" if a[0] == "status" else "sha"),
            patch_task("land_check", return_value=""),
            patch_task("save_patch", side_effect=save),
            mock.patch.object(W, "push_branch_mr", return_value=("failed", "g/lmb!7")),
            mock.patch.object(W, "called_tool", return_value=True),
            patch_task("repo_dir", return_value="lmb"),
        ):
            out = T.task_one(ctx, {"id": "ADAS-1"})
        status = out["details"][0]["status"]
        self.assertIn("push не удался; патч правки:", status)
        self.assertTrue(os.path.exists(status.split("патч правки: ")[1].split()[0]))

    def test_continuation_step_not_first(self):
        """27.11 (ревью): продолжение с ждущим шагом n=2 — метки по n шага, а не по позиции (был KeyError)."""
        tmp = tempfile.mkdtemp(prefix="task_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        ctx = Context(
            Settings({"workspace": tmp}), SimpleNamespace(gitlab=FakeGitlab([]), jira=FakeJira([TICKET])),
            Ledger(os.path.join(tmp, "var", "ledger.sqlite3")), Logger(quiet=True), dry_run=False,
        )
        plan = {"steps": [{"n": 2, "repo": "g/adcu", "title": "t", "action": "поправить", "test": ""}]}
        seen = []

        def turn(ctx, prompt, **kw):
            seen.append(prompt)
            raise RuntimeError("стоп после промпта")

        with (
            patch_task("_checkout", return_value=("/wt", "orc/ADAS-1", "")),
            patch_task("repo_dir", return_value="adcu"),
            patch_task("_turn", side_effect=turn),
        ):
            with self.assertRaisesRegex(RuntimeError, "стоп после промпта"):
                T.implement(ctx, "ADAS-1", plan, "ses", None)
        self.assertIn("#1 (1.1) [adcu/", seen[0])
