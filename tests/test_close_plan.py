"""close_plan: шаги до закрытия задач и эпиков с исполнителем (я / демон / другие)."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.care.tickets import close_plan as CP
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import units
from orchestrator.services.mcp import orc_state

MR = {"id": "g/lmb!182", "project": "g/lmb", "web_url": "https://gl/lmb/182"}


class _Gl:
    def __init__(self, sig):
        self.sig = sig

    def mrs_for_ticket(self, key):
        return [MR] if key == "ADAS-1" else []

    def get_mr(self, mid):
        return MR

    def mr_signals(self, mr):
        return self.sig


class _Jira:
    def __init__(self, rows, kids=()):
        self.rows, self.kids = rows, list(kids)

    def search(self, jql, limit=20):
        return self.kids if "Epic Link" in jql else self.rows


class TestClosePlan(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "traces"))
        self.ledger = Ledger(os.path.join(tmp, "l.sqlite3"))
        self.calls = []

    def ctx(self, gl, jira):
        oc = SimpleNamespace(
            run_json=lambda prompt, **kw: (
                self.calls.append(prompt) or {"steps": [{"who": "демон", "what": "разобрать беги 25.09"}]},
                "s",
            )
        )
        return Context(
            Settings({"workspace": os.path.dirname(self.ledger.path)}),
            SimpleNamespace(gitlab=gl, jira=jira, opencode=oc),
            self.ledger,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def test_task_steps_epic_and_digest(self):
        rows = [
            {"key": "ADAS-1", "type": "Задача", "summary": "LMB полоса", "status": "В работе", "epic": "ADAS-9"},
            {"key": "ADAS-2", "type": "Задача", "summary": "анализ", "status": "Backlog", "description": "найти"},
            {"key": "ADAS-3", "type": "Задача", "summary": "ждёт", "status": "Need Info"},
        ]
        kids = [
            {"key": "ADAS-1", "status": "В работе", "status_category": "indeterminate", "assignee": "Я"},
            {"key": "ADAS-7", "status": "Backlog", "status_category": "new", "assignee": "Даниил", "summary": "края"},
            {"key": "ADAS-8", "status": "Готово", "status_category": "done", "assignee": "Я"},
        ]
        gl = _Gl(
            {
                "ci": "success",
                "reviewers": 1,
                "approved": 0,
                "approvals_required": 1,
                "unresolved": 2,
                "last_by_me": False,
                "updated_days": 3,
            }
        )
        self.ledger.set_state("task.ADAS-3.wait", json.dumps({"needs": "ждём мержа adas/adas-spec!159"}))
        ctx = self.ctx(gl, _Jira(rows, kids))
        items = CP.order(ctx, CP.select(ctx, None))
        self.assertEqual([i["key"] for i in items], ["ADAS-1", "ADAS-2", "ADAS-3", "ADAS-9"])
        out = {i["key"]: CP.one(ctx, i) for i in items}
        self.assertEqual(
            out["ADAS-1"]["steps"],
            [{"who": "демон", "what": "[lmb!182](https://gl/lmb/182): открытых тредов 2 — ответить на ревью"}],
        )
        self.assertEqual(
            [(x["who"], x["what"], x.get("auto")) for x in out["ADAS-2"]["steps"]],
            [("демон", "разобрать беги 25.09", True)],
        )  # модель; шаг демона — с заданием
        self.assertEqual(len(self.calls), 1)  # ADAS-3: шаги из состояния — без модели
        self.assertEqual([s["who"] for s in out["ADAS-3"]["steps"]], ["я", "другие"])
        ep = out["ADAS-9"]
        self.assertEqual(ep["progress"], [1, 3])
        self.assertIn("ADAS-1 [В работе]: [lmb!182]", ep["steps"][0]["what"])
        self.assertEqual(len(ep["steps"]), 1)  # эпик моих задач, не мой: чужие дети — не мои шаги
        CP.one(ctx, items[1])  # тот же тикет — модель из кеша
        self.assertEqual(len(self.calls), 1)
        st = orc_state.status("ADAS-3", self.ledger)
        self.assertIn("до закрытия:\n  [я] Need Info", st)
        dg = "\n".join(CP.digest_lines(self.ledger))
        self.assertIn("эпик [ADAS-9]", dg)
        self.assertIn("[ADAS-3](https://jira.e-kama.com/browse/ADAS-3) ждёт: Need Info", dg)
        self.assertNotIn("ADAS-1](", dg.split("\n", 1)[1])  # у ADAS-1 шагов от меня нет

    def test_ready_mr_and_merged_ticket(self):
        gl = _Gl({"ci": "success", "reviewers": 1, "approved": 1, "approvals_required": 1, "unresolved": 0})
        ctx = self.ctx(gl, _Jira([]))
        steps, n = CP.mr_steps(ctx, "ADAS-1")
        self.assertEqual((n, steps[-1]), (1, {"who": "я", "what": "[lmb!182](https://gl/lmb/182): готов — влить"}))
        self.ledger.set_state("ticket_mrs.ADAS-5", json.dumps({"mrs": [{"state": "merged"}]}))
        st = CP.state_steps(ctx, {"key": "ADAS-5", "status": "In Review"}, 0)
        self.assertEqual(st, [{"who": "я", "what": "все MR влиты (1) — перевести тикет в Done (jira-close спросит)"}])


if __name__ == "__main__":
    unittest.main()


class TestDigestSection(unittest.TestCase):
    def test_epic_with_open_mr_not_closed_and_dedupe(self):
        tmp = tempfile.mkdtemp()
        led = Ledger(os.path.join(tmp, "l.sqlite3"))
        gl = _Gl({"ci": "success", "reviewers": 2, "approved": 2, "approvals_required": 1, "unresolved": 0})
        gl.mrs_for_ticket = lambda key: [MR] if key == "ADAS-9" else []  # MR у самого эпика
        kids = [{"key": "ADAS-8", "status": "Готово", "status_category": "done"}]
        ctx = Context(
            Settings({}),
            SimpleNamespace(gitlab=gl, jira=_Jira([], kids), opencode=None),
            led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        ep = CP.epic(ctx, {"key": "ADAS-9", "summary": "эпик", "mine": True})
        self.assertEqual(ep["steps"], [{"who": "я", "what": "[lmb!182](https://gl/lmb/182): готов — влить"}])
        long = "Проверить, что ADAS-52713 влита и adas-spec зарелижен — без этого задача не стартует, потом написать техплан по трём сложным деталям: сброс горизонта, перенос позы и выбор сегмента"
        units.put(
            led,
            "ADAS-1",
            "close",
            {"key": "ADAS-1", "kind": "task", "title": "t", "steps": [{"who": "я", "what": long}]},
        )
        units.put(
            led,
            "ADAS-2",
            "close",
            {"key": "ADAS-2", "kind": "task", "title": "t2", "steps": [{"who": "я", "what": "x"}]},
        )
        lines = CP.digest_lines(led, shown={"ADAS-2"})
        self.assertEqual(len([ln for ln in lines if "ADAS-2]" in ln]), 0)  # уже в «ждут тебя»
        task = next(ln for ln in lines if "ADAS-1]" in ln)
        self.assertTrue(task.endswith("…") and "  " not in task)
        self.assertIn(
            "эпик [ADAS-9](https://jira.e-kama.com/browse/ADAS-9) эпик — закрыто 1/1; твой ход: lmb!182: готов — влить",
            lines[0],
        )
        self.assertEqual(CP._clip("слово " * 40, 30), "слово слово слово слово слово…")

    def test_journal_feeds_narrator(self):
        from orchestrator.agents.reports import digest as D

        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        units.event(led, "mr:g/adcu!2830", "демон", "падает у всех — не код этого MR: «test-status::neo 6/6»")
        ctx = SimpleNamespace(ledger=led)
        u = {"kind": "mr", "key": "", "mrs": [{"id": "g/adcu!2830", "title": "appware 2.7"}]}
        self.assertIn("падает у всех", D._journal(ctx, u))
        self.assertEqual(D._journal(ctx, {"kind": "ticket", "key": "ADAS-1", "mrs": []}), "")


class TestReviewFixes(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        os.makedirs(os.path.join(os.path.dirname(self.led.path), "traces"), exist_ok=True)

    def ctx(self, gl, jira, oc=None):
        return Context(
            Settings({"workspace": os.path.dirname(self.led.path)}),
            SimpleNamespace(gitlab=gl, jira=jira, opencode=oc),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def test_closed_unmerged_mr_is_my_decision_not_daemon_redo(self):
        """26.11 ADAS-55324: я закрыл !2949 — демон взял «план есть, MR нет» и собрался заводить новый MR."""
        ctx = self.ctx(None, None)
        units.put(self.led, "ADAS-55324", "plan", {"type": "feature", "steps": [{"repo": "adas/mw/adcu/adcu_soc_sw"}]})
        units.put(self.led, "ADAS-55324", "mrs", {"mrs": [{"id": "adas/mw/adcu/adcu_soc_sw!2949", "state": "closed"}]})
        steps = CP.state_steps(ctx, {"key": "ADAS-55324", "status": "В работе"}, 0)
        self.assertFalse([s for s in steps if s.get("auto")], steps)
        mine = [s for s in steps if "закрыт без влития" in s["what"]]
        self.assertEqual(mine[0]["who"], CP.ME)
        self.assertIn("!2949", mine[0]["what"])
        units.put(self.led, "ADAS-55325", "plan", {"type": "feature", "steps": [{"repo": "x"}]})
        fresh = CP.state_steps(ctx, {"key": "ADAS-55325", "status": "В работе"}, 0)
        self.assertTrue([s for s in fresh if s.get("auto")])  # без MR вообще — как раньше, шаг демона

    def test_waiting_task_is_my_step_not_daily_redo(self):
        """26.11 ADAS-55322: прогон кончился «ждём: …», MR нет — демон брал шаг каждое утро заново."""
        ctx = self.ctx(None, None)
        units.put(self.led, "ADAS-55322", "plan", {"type": "bugfix", "steps": [{"repo": "adas/motion-planning"}]})
        units.put(self.led, "ADAS-55322", "wait", {"mrs": [], "needs": "1) Полный TimeScale — после данных шага 0а"})
        steps = CP.state_steps(ctx, {"key": "ADAS-55322", "status": "В работе"}, 0)
        self.assertFalse([s for s in steps if s.get("auto")], steps)
        mine = [s for s in steps if s["what"].startswith("задача ждёт")]
        self.assertEqual(mine[0]["who"], CP.ME)
        self.assertIn("TimeScale", mine[0]["what"])

    def test_closed_task_steps_pruned(self):
        units.put(
            self.led, "ADAS-OLD", "close", {"key": "ADAS-OLD", "kind": "task", "steps": [{"who": "я", "what": "влить"}]}
        )
        units.put(self.led, "ADAS-OLD", "close_model", {"sig": "x"})
        ctx = self.ctx(_Gl({}), _Jira([{"key": "ADAS-1", "type": "Задача", "summary": "t", "status": "В работе"}]))
        CP.select(ctx, None)
        self.assertEqual(units.get(self.led, "ADAS-OLD", "close"), {})
        self.assertEqual(units.get(self.led, "ADAS-OLD", "close_model"), {})

    def test_my_child_without_steps_not_others(self):
        units.put(self.led, "ADAS-2", "close", {"key": "ADAS-2", "kind": "task", "steps": []})
        kids = [{"key": "ADAS-2", "status": "В работе", "status_category": "indeterminate", "assignee": "Я"}]
        ep = CP.epic(self.ctx(_Gl({}), _Jira([], kids)), {"key": "ADAS-9", "summary": "e", "mine": True})
        self.assertEqual(ep["steps"], [])

    def test_stale_mr_cache_refreshed_for_done_step(self):
        units.put(self.led, "ADAS-5", "mrs", {"at": 9e9, "mrs": [{"project": "g/p", "state": "opened"}]})
        gl = _Gl({})
        gl.mrs_for_ticket = lambda key, state="opened": (
            [{"project": "g/p", "state": "merged"}] if state == "all" else []
        )
        steps = CP.state_steps(self.ctx(gl, _Jira([])), {"key": "ADAS-5", "status": "В работе"}, 0)
        self.assertEqual(steps, [{"who": "я", "what": "все MR влиты (1) — перевести тикет в Done"}])

    def test_model_budget_per_day_across_runs(self):
        calls = []
        oc = SimpleNamespace(
            run_json=lambda prompt, **kw: (calls.append(1) or {"steps": [{"who": "я", "what": "s"}]}, "s")
        )
        for i in range(15):  # разные run_id (события раз в минуту) — лимит общий на сутки
            c = self.ctx(_Gl({}), _Jira([]), oc)
            c.run_id = f"r{i}"
            CP.model_step(c, {"key": f"ADAS-{i}", "summary": "t", "status": "Backlog", "updated": str(i)})
        self.assertEqual(len(calls), 12)
        self.assertEqual([k for k in self.led.states("close_plan.model_calls")], ["close_plan.model_calls"])
