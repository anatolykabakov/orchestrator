"""task_review: ревью задачи целиком — пробелы с цитатой из тикета → work в MR задачи / к тебе; закрытие ждёт ревью."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.care.tickets import close as C
from orchestrator.agents.care.tickets import task_review as R
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab, FakeJira
from orchestrator.services.engines.base import EngineBase

DESC = (
    "Что сделать:\n* актуализировать существующую доку по appware: параметр менеджер\n"
    "* пошаговый туториал: как объявлять параметры"
)


def _mr(iid, state, sha="aaa"):
    return {
        "id": f"a/aw!{iid}",
        "project": "a/aw",
        "iid": iid,
        "state": state,
        "sha": sha,
        "title": "ADAS-7: туториал",
        "branch": "orc/ADAS-7",
        "web_url": f"https://gl/a/aw/-/merge_requests/{iid}",
    }


class Eng(EngineBase):
    def __init__(self, data):
        self.data, self.prompts = data, []

    def run_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.data, "ses_r"


class TestTaskReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "ledger.sqlite3"))
        self.jira = FakeJira(
            [{"id": "ADAS-7", "title": "Доки appware", "summary": "Доки appware", "description": DESC}]
        )
        self.gl = FakeGitlab([])
        self.gl.diff = lambda mr_id: "+++ src/tutorials/18/main.cpp"
        self.gl.get_mr = lambda mr_id: {"id": mr_id, "mine": True}
        self.cache_s = 0

    def _ctx(self, eng, **review):
        services = SimpleNamespace(jira=self.jira, gitlab=self.gl, engine=eng)
        return Context(
            Settings(
                {
                    "workspace": self.tmp,
                    "task_review": {"enabled": True, "min_interval_min": 0, "during_work": True, **review},
                    "event_jobs": {"task-review": 0},
                    "jira_close": {"mrs_cache_s": self.cache_s},
                }
            ),
            services,
            self.ledger,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def test_queued_work_runs_through_work_execute(self):
        # 18.11: run_queued звал удалённый inbox.jira._do_work — ImportError на каждом задании
        from unittest import mock

        ctx = self._ctx(Eng({}))
        reports = []
        ctx.report = lambda target, text, once="": reports.append(text)
        p = {"ticket": "ADAS-7", "mr": _mr(1, "opened"), "tasks": [[1, {"task": "доки параметров"}]]}
        done = {1: {"summary": "доки", "result": ""}}
        with (
            mock.patch.object(R.work, "foreign_recent", return_value=[]),
            mock.patch.object(R, "open_task_session", return_value=("ses", "")),
            mock.patch.object(R, "save_session"),
            mock.patch.object(R.work, "execute", return_value=(done, {}, "abc1234", True, "ses", False)) as ex,
        ):
            got = R.fill_gaps(ctx, p)
        self.assertEqual(got, {"ticket": "ADAS-7", "status": "done", "done": 1, "left": 0})
        self.assertIn("доки параметров", ex.call_args[0][4]("repo"))
        self.assertTrue(any("дописал" in t for t in reports))

    def test_nothing_to_change_is_done_not_failed(self):
        """27.11 (ревью): кодер нашёл, что нужное уже есть (pushed=None) — сделано, без ложного «❗ правка не легла»."""
        from unittest import mock

        ctx = self._ctx(Eng({}))
        reports = []
        ctx.report = lambda target, text, once="": reports.append(text)
        p = {"ticket": "ADAS-7", "mr": _mr(1, "opened"), "tasks": [[1, {"task": "доки параметров"}]]}
        done = {1: {"summary": "доки уже есть", "result": ""}}
        with (
            mock.patch.object(R.work, "foreign_recent", return_value=[]),
            mock.patch.object(R, "open_task_session", return_value=("ses", "")),
            mock.patch.object(R, "save_session"),
            mock.patch.object(R.work, "execute", return_value=(done, {}, "", None, "ses", False)),
        ):
            got = R.fill_gaps(ctx, p)
        self.assertEqual(got, {"ticket": "ADAS-7", "status": "done", "done": 1, "left": 0})
        self.assertFalse(any("❗" in t for t in reports))
        self.assertTrue(any("ничего не менял" in t for t in reports))

    def test_verify_drops_gaps_without_ticket_quote(self):
        gaps = [
            {"quote": "актуализировать существующую доку по appware", "missing": "нет docs", "mr": "a/aw!1"},
            {"quote": "добавить CI-джобу для доков", "missing": "нет CI", "mr": "a/aw!1"},
            {"quote": "пошаговый   туториал: как объявлять", "missing": "нет текста", "mr": "x!9"},
        ]
        out = R.verify(gaps, DESC, {"a/aw!1"})
        self.assertEqual([g["missing"] for g in out], ["нет docs", "нет текста"])
        self.assertEqual(out[1]["mr"], "")  # MR не из открытых моих — к человеку

    def test_gap_with_open_mr_goes_to_work_queue_once_per_sha(self):
        self.gl.ticket_mrs = {"ADAS-7": [_mr(1, "opened")]}
        eng = Eng(
            {
                "done": False,
                "summary": "только пример",
                "gaps": [
                    {"quote": "актуализировать существующую доку по appware", "missing": "нет docs/", "mr": "a/aw!1"}
                ],
            }
        )
        ctx = self._ctx(eng)
        items = R.select(ctx, None)
        self.assertEqual(len(items), 1)
        out = R.review_one(ctx, items[0])
        self.assertEqual(out["queued"], 1)
        self.assertIn("комментарии не читай", eng.prompts[0])
        self.assertIn("taskreview-ADAS-7", eng.prompts[0])
        rows = self.ledger.work_items()
        self.assertEqual([r["kind"] for r in rows], [R.WORK_KIND])
        self.assertIn("актуализировать", json.loads(rows[0]["payload"])["tasks"][0][1]["task"])
        self.assertIn("доделываю в aw!1", ctx.reports[-1])
        self.assertEqual(R.select(ctx, None), [])  # тот же head — повторно не ревьюим
        self.gl.ticket_mrs["ADAS-7"][0]["sha"] = "bbb"
        self.assertEqual(len(R.select(ctx, None)), 1)  # новый коммит — новое ревью

    def test_close_waits_for_clean_review(self):
        self.gl.ticket_mrs = {"ADAS-7": [_mr(1, "merged")]}
        ctx = self._ctx(Eng({"done": True, "summary": "Добавлены user guide и туториал 18.", "gaps": []}))
        self.assertTrue(C.one(ctx, "ADAS-7")["waiting_review"])  # ревью этого набора ещё не было
        R.review_one(ctx, R.select(ctx, None)[0])
        self.ledger.set_state("task.ADAS-7.plan", json.dumps({"type": "feature", "steps": [{"repo": "a/aw"}]}))
        out = C.one(ctx, "ADAS-7")
        self.assertTrue(out["closed"])
        self.assertIn("Добавлены user guide и туториал 18.", self.jira.commented[-1][1])

    def test_close_blocked_by_review_gaps(self):
        self.gl.ticket_mrs = {"ADAS-7": [_mr(1, "merged")]}
        ctx = self._ctx(
            Eng(
                {
                    "done": False,
                    "summary": "",
                    "gaps": [{"quote": "пошаговый туториал: как объявлять параметры", "missing": "нет текста"}],
                }
            )
        )
        out = R.review_one(ctx, R.select(ctx, None)[0])
        self.assertEqual(out["human"], 1)  # всё смержено — дописать некуда, к тебе
        self.assertIn("❗ к тебе: ревью задачи", ctx.reports[-1])
        self.ledger.set_state("task.ADAS-7.plan", json.dumps({"type": "feature", "steps": [{"repo": "a/aw"}]}))
        self.assertEqual(C.one(ctx, "ADAS-7")["review_gaps"], 1)
        self.assertEqual(self.jira.transitions, [])

    def test_analysis_ticket_not_closed_by_merged_mrs(self):
        self.gl.ticket_mrs = {"ADAS-7": [_mr(1, "merged")]}
        ctx = self._ctx(
            Eng(
                {
                    "code_task": False,
                    "done": True,
                    "summary": "MR — логирование для анализа",
                    "gaps": [{"quote": "пошаговый туториал: как объявлять параметры", "missing": "x"}],
                }
            )
        )
        out = R.review_one(ctx, R.select(ctx, None)[0])
        self.assertTrue(out["analysis"])
        self.assertEqual(self.ledger.work_items(), [])
        self.assertFalse(R.state(ctx, "ADAS-7")["done"])
        res = C.one(ctx, "ADAS-7")
        self.assertTrue(res["analysis"])
        self.assertEqual(self.jira.transitions, [])
        self.assertFalse(any("закрыть?" in r for r in ctx.reports))

    def test_ticket_mrs_cached_between_jobs(self):
        from orchestrator.agents.care.tickets.ticket_mrs import all_mrs

        calls = []
        self.gl.mrs_for_ticket = lambda key, repo=None, state="opened": calls.append(key) or [_mr(1, "opened")]
        self.cache_s = 600
        ctx = self._ctx(Eng({}))
        R.select(ctx, None)
        C.progress(ctx, "ADAS-7")  # jira-close в том же окне — из кэша
        self.assertEqual(calls, ["ADAS-7"])
        C.progress(ctx, "ADAS-7", cached=False)  # команда «закрой» — всегда свежий поиск
        self.assertEqual(len(calls), 2)
        self.assertEqual(all_mrs(ctx, "ADAS-7")[0]["id"], "a/aw!1")


class TestRetry429(unittest.TestCase):
    def test_retry_then_ok(self):
        import io
        import urllib.error
        from unittest import mock
        from orchestrator.services.gitlab_api import base

        n = {"k": 0}

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake(req, timeout=30):
            n["k"] += 1
            if n["k"] < 3:
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "0"}, None)
            return Resp(b'{"ok": 1}')

        with mock.patch.object(base.urllib.request, "urlopen", fake), mock.patch.object(base.time, "sleep") as sl:
            self.assertEqual(base._Pat("https://gl", "t").json("GET", "/x"), {"ok": 1})
        self.assertEqual(n["k"], 3)
        self.assertEqual([c.args[0] for c in sl.call_args_list], [2.0, 5.0])


if __name__ == "__main__":
    unittest.main()


class TestAutofixCap(unittest.TestCase):
    def test_second_round_goes_to_human(self):
        t = TestTaskReview()
        t.setUp()
        t.gl.ticket_mrs = {"ADAS-7": [_mr(1, "opened")]}
        gap = {
            "done": False,
            "summary": "",
            "gaps": [{"quote": "актуализировать существующую доку по appware", "missing": "нет docs/", "mr": "a/aw!1"}],
        }
        ctx = t._ctx(Eng(gap))
        self.assertEqual(R.review_one(ctx, R.select(ctx, None)[0])["queued"], 1)
        t.gl.ticket_mrs["ADAS-7"][0]["sha"] = "bbb"  # своя правка — новый head
        out = R.review_one(ctx, R.select(ctx, None)[0])
        self.assertEqual((out["queued"], out["human"]), (0, 1))
        self.assertIn("после автоправки (1)", ctx.reports[-1])

    def test_cap_is_reported_once_per_gap_not_per_head(self):
        # ADAS-55267: head MR двигали бамп и правки — «больше не правлю» пришло 7 раз за вечер
        t = TestTaskReview()
        t.setUp()
        t.gl.ticket_mrs = {"ADAS-7": [_mr(1, "opened")]}
        quote = "актуализировать существующую доку по appware"
        eng = Eng({"done": False, "summary": "", "gaps": [{"quote": quote, "missing": "нет docs/", "mr": "a/aw!1"}]})
        ctx = t._ctx(eng)
        R.review_one(ctx, R.select(ctx, None)[0])  # правка в очередь
        caps = []
        for n, sha in enumerate(("bbb", "ccc", "ddd")):
            t.gl.ticket_mrs["ADAS-7"][0]["sha"] = sha
            eng.data["gaps"][0]["missing"] = f"по-прежнему нет docs/ (пересказ {n})"
            R.review_one(ctx, R.select(ctx, None)[0])
            caps = [r for r in ctx.reports if "после автоправки" in r]
        self.assertEqual(len(caps), 1)


class TestThrottle(unittest.TestCase):
    def test_full_review_waits_for_the_interval(self):
        t = TestTaskReview()
        t.setUp()
        t.gl.ticket_mrs = {"ADAS-7": [_mr(1, "opened")]}
        ctx = t._ctx(Eng({"done": True, "summary": "ok", "gaps": []}), min_interval_min=180)
        R.review_one(ctx, R.select(ctx, None)[0])
        t.gl.ticket_mrs["ADAS-7"][0]["sha"] = "bbb"  # бамп / ребейз сдвинул head
        self.assertEqual(R.select(ctx, None), [])  # ждёт интервала
        ctx.ledger.set_state("task_review.at.ADAS-7", "0")
        self.assertEqual(len(R.select(ctx, None)), 1)  # интервал прошёл — ревью


class TestFollowup(unittest.TestCase):
    def test_only_autopush_goes_to_targeted_check(self):
        import json as _j

        t = TestTaskReview()
        t.setUp()
        t.gl.ticket_mrs = {"ADAS-7": [_mr(1, "opened", sha="aaa")]}
        t.gl.cli = SimpleNamespace(
            json=lambda *a, **k: {"diffs": [{"old_path": "docs/x.md", "new_path": "docs/x.md", "diff": "+текст"}]}
        )
        t.gl._enc = lambda p: p
        gap = {
            "done": False,
            "summary": "",
            "gaps": [{"quote": "актуализировать существующую доку по appware", "missing": "нет docs/", "mr": "a/aw!1"}],
        }
        ctx = t._ctx(Eng(gap))
        R.review_one(ctx, R.select(ctx, None)[0])  # полное: пробел, автоправка в очередь
        ctx.ledger.set_state("task_review.autopush.ADAS-7", _j.dumps({"a/aw!1": "bbb"}))  # её пуш
        t.gl.ticket_mrs["ADAS-7"][0]["sha"] = "bbb000"
        item = R.select(ctx, None)[0]
        self.assertEqual(item.get("mode"), "followup")
        eng = Eng({"items": [{"n": 1, "closed": True, "where": "docs/x.md"}]})
        ctx.services.engine = eng
        out = R.review_one(ctx, item)
        self.assertTrue(out["done"] and out["followup"])
        self.assertIn("Новых пробелов не ищи", eng.prompts[0])
        self.assertTrue(R.state(ctx, "ADAS-7")["done"])

    def test_human_commit_means_full_review(self):
        import json as _j

        t = TestTaskReview()
        t.setUp()
        t.gl.ticket_mrs = {"ADAS-7": [_mr(1, "opened", sha="aaa")]}
        gap = {
            "done": False,
            "summary": "",
            "gaps": [{"quote": "актуализировать существующую доку по appware", "missing": "нет docs/", "mr": "a/aw!1"}],
        }
        ctx = t._ctx(Eng(gap))
        R.review_one(ctx, R.select(ctx, None)[0])
        ctx.ledger.set_state("task_review.autopush.ADAS-7", _j.dumps({"a/aw!1": "bbb"}))
        t.gl.ticket_mrs["ADAS-7"][0]["sha"] = "ccc"  # коммит не от демона
        self.assertIsNone(R.select(ctx, None)[0].get("mode"))


class TestTaskReplySummary(unittest.TestCase):
    """Итог задачи в тред — коротко: MR и число правок, не сделанное — счётом со ссылкой на тикет."""

    def test_short(self):
        from unittest import mock

        from orchestrator.agents.inbox import mm_work
        from orchestrator.services import identity

        t = "[ADAS-52978]: Python user guide"
        det = [
            {
                "n": 1,
                "repo": "adas/software/appware",
                "title": t,
                "mr": "adas/software/appware!369",
                "status": "запушено",
            },
            {
                "n": 2,
                "repo": "adas/software/appware",
                "title": t,
                "mr": "adas/software/appware!369",
                "status": "запушено",
            },
            {"n": 3, "repo": "adas/software/appware", "title": t, "status": "пропущен: MR заводит оркестратор"},
            {"n": 4, "repo": "adas/adas-spec", "title": "поле", "status": "пропущен: ждёт релиза"},
            {"n": 5, "action": "анализ", "status": "готово"},
        ]
        with (
            mock.patch.object(identity, "gitlab_url", return_value="https://gl"),
            mock.patch.object(identity, "jira_url", return_value="https://jira"),
        ):
            text = mm_work._task_summary("ADAS-52978", det)
        self.assertEqual(
            text,
            "ADAS-52978 — MR: [appware!369](https://gl/adas/software/appware/-/merge_requests/369)"
            " (2 правки); не сделано: 2 — appware — пропущен: MR заводит оркестратор; adas-spec — пропущен: ждёт"
            " релиза (итог — в [тикете](https://jira/browse/ADAS-52978))",
        )
        self.assertEqual(
            [mm_work._plural(n) for n in (1, 2, 5, 11, 21, 22)],
            ["правка", "правки", "правок", "правок", "правка", "правки"],
        )


class TestPlanItems(unittest.TestCase):
    """План: шаг правки = репа с items → внутренние шаги по подпунктам; номера 1.1… по порядку реп."""

    def test_labels_and_text(self):
        from orchestrator.agents.task import plan_text, step_labels

        steps = [
            {"n": 1, "repo": "a/x", "title": "T", "action": "код"},
            {"n": 2, "repo": "a/x", "title": "T", "action": "тест"},
            {"n": 3, "repo": "a/y", "title": "U", "action": "пин"},
            {"n": 4, "repo": "a/x", "title": "T", "action": "доки"},
        ]  # модель раздробила — группируем по репе
        self.assertEqual(step_labels(steps), {1: "1.1", 2: "1.2", 3: "2.1", 4: "1.3"})
        txt = plan_text(steps)
        self.assertIn("  1. a/x — T", txt)
        self.assertIn("     1.3 доки", txt)


class TestEventDriven(unittest.TestCase):
    def test_between_full_scans_only_woken_tickets_and_no_api_without_events(self):
        import os
        import tempfile
        import time as _t
        from types import SimpleNamespace

        from orchestrator.agents.care.events import wake
        from orchestrator.core.context import Context, Logger
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        calls = []

        class Jira:
            def search(self, *a, **k):
                calls.append("jira")
                return []

        ctx = Context(
            Settings({"task_review": {"enabled": True}}),
            SimpleNamespace(jira=Jira(), gitlab=None),
            led,
            Logger(quiet=True),
            dry_run=False,
        )
        led.set_state("wake.full.task-review", str(_t.time()))
        self.assertEqual(R.select(ctx, None), [])
        self.assertEqual(calls, [])  # без событий — ни Jira, ни GitLab
        wake.poke(ctx, "task-review", "ADAS-9")
        self.assertEqual(wake.gate(ctx, "task-review"), (False, {"ADAS-9"}))
        self.assertIsNone(wake.gate(ctx, "task-review"))  # ключи забраны


class TestOnlyFinalByDefault(unittest.TestCase):
    def test_open_mr_skipped_review_mr_checks_it(self):
        import os
        import tempfile
        from types import SimpleNamespace

        from orchestrator.core.context import Context, Logger
        from orchestrator.core.ledger import Ledger
        from orchestrator.core.settings import Settings

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        ctx = Context(
            Settings({"task_review": {"enabled": True}, "event_jobs": {"task-review": 0}}),
            SimpleNamespace(jira=None, gitlab=None),
            led,
            Logger(quiet=True),
            dry_run=False,
        )
        from unittest import mock

        with (
            mock.patch.object(R, "my_tickets", return_value=[{"key": "ADAS-1"}]),
            mock.patch.object(R, "all_mrs", return_value=[{"id": "a/b!1", "state": "opened", "sha": "x"}]),
        ):
            self.assertEqual(R.select(ctx, None), [])
