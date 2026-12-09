"""Открытые пункты / пререквизиты задач (agents/open_items) и task_wait.remember: needs плана → чего ждём → проверка → продолжение задачи."""

import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents import open_items as P
from orchestrator.agents.open_items import one as P1
from orchestrator.agents.task import wait as TW
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import units


class _Gl:
    def __init__(self, states):
        self.states, self.tags, self.sig = states, {}, {}

    def mr_state(self, proj, iid):
        st = self.states.get(f"{proj}!{iid}", "opened")
        return {"state": st, "merge_sha": "m1" if st == "merged" else ""}

    def tags_containing(self, proj, sha):
        return self.tags.get(proj, [])

    def get_mr(self, mid):
        return {"id": mid}

    def mr_signals(self, mr):
        return self.sig


class TestPrereqs(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.gl = _Gl({})
        self.comments = []
        self.reports = []
        jira = SimpleNamespace(comments_full=lambda key: self.comments)
        self.ctx = Context(
            Settings({}),
            SimpleNamespace(gitlab=self.gl, jira=jira),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        self.ctx.report = lambda target, text, once="": self.reports.append(text)

    def run_check(self):
        return [P1.check(self.ctx, it) for it in P1.select(self.ctx, None)]

    def test_needs_to_prereqs(self):
        with mock.patch("orchestrator.core.services.facts.packages", return_value={"adas-spec": "adas/adas-spec"}):
            TW.remember(
                self.ctx,
                "ADAS-1",
                "ждём мержа adas/adas-spec!159, потом пин adas-spec; проверить на заезде; "
                "ответ от Ivan Lyapin по порогу",
            )
        types = sorted(p["kind"] for p in P.items(self.led, "ADAS-1"))
        self.assertEqual(types, ["answer", "merge", "package", "ride"])
        self.assertEqual(units.wait(self.led, "ADAS-1")[:10], "ждём мержа")
        with mock.patch("orchestrator.core.services.facts.packages", return_value={}):
            TW.remember(self.ctx, "ADAS-2", "релиз adas/adas-spec!159")
            TW.remember(self.ctx, "ADAS-3", "согласовать формат с командой DA")
        self.assertEqual([p["kind"] for p in P.items(self.led, "ADAS-2")], ["release"])
        self.assertEqual([p["kind"] for p in P.items(self.led, "ADAS-3")], ["manual"])

    def test_analysis_and_nothing_blocking_make_no_prereqs(self):
        # 19.11, ADAS-52487: «Ничего блокирующего нет: бэг и топики скачаны…» дало «заезд с фиксом» и пины tsr/tlr
        pk = {"navigation": "g/nav", "tsr": "g/tsr", "tlr": "g/tlr"}
        with mock.patch("orchestrator.core.services.facts.packages", return_value=pk):
            TW.remember(self.ctx, "ADAS-1", "Ничего блокирующего нет: бэг и топики скачаны, re-scope на ноды tlr/tsr")
            self.assertEqual(P.items(self.led, "ADAS-1"), [])
            self.assertEqual(units.get(self.led, "ADAS-1", "wait"), {})
            units.put(self.led, "ADAS-2", "plan", {"type": "analysis"})
            TW.remember(self.ctx, "ADAS-2", "ответ от Ivan Lyapin; пин navigation после заезда")
            self.assertEqual([p["kind"] for p in P.items(self.led, "ADAS-2")], ["answer"])
            TW.remember(self.ctx, "ADAS-3", "сравнить на бэге tsr и tlr")  # без «пин» — не пин пакета
            self.assertEqual([p["kind"] for p in P.items(self.led, "ADAS-3")], ["manual"])

    def test_merge_then_resume_once(self):
        with mock.patch("orchestrator.core.services.facts.packages", return_value={}):
            TW.remember(self.ctx, "ADAS-1", "после мержа adas/adas-spec!159")
        self.assertEqual(self.run_check()[0]["closed"], 0)
        self.gl.states["adas/adas-spec!159"] = "merged"
        out = self.run_check()
        self.assertTrue(out[0]["resumed"])
        row = self.led.work_items("queued")[0]
        self.assertEqual(row["kind"], TW.RESUME_KIND)
        self.assertIn("мерж adas/adas-spec!159 — влит", json.loads(row["payload"])["request"])
        self.assertEqual(self.run_check(), [])  # всё закрыто — не проверяем
        self.assertIn("дождались", [e["src"] for e in units.events(self.led, "ADAS-1", 10)])

    def test_mr_closed_without_merge_stops_task_and_asks_me(self):
        # 28.11 (ревью сессий 26.11, ADAS-55324): MR закрыли без мержа — пункт «выполнен», task.resume шёл дальше
        with mock.patch("orchestrator.core.services.facts.packages", return_value={}):
            TW.remember(self.ctx, "ADAS-1", "после мержа adas/adas-spec!159")
        self.gl.states["adas/adas-spec!159"] = "closed"
        out = self.run_check()
        self.assertEqual((out[0]["closed"], out[0]["resumed"]), (0, False))
        self.assertEqual(self.led.work_items("queued"), [])
        self.assertTrue(any("❗ к тебе" in r and "без мержа" in r for r in self.reports))

    def test_unmerged_keeps_task_stopped_when_another_wait_closes_later(self):
        # ревью 28.11: закрытый «без мержа» пункт не держал задачу — второй дождавшийся пункт ставил task.resume
        with mock.patch("orchestrator.core.services.facts.packages", return_value={}):
            TW.remember(self.ctx, "ADAS-1", "после мержа adas/adas-spec!159 и adas/appware!387")
        self.gl.states["adas/adas-spec!159"] = "closed"
        self.run_check()
        self.gl.states["adas/appware!387"] = "merged"
        out = self.run_check()
        self.assertFalse(out[0]["resumed"])
        self.assertEqual(self.led.work_items("queued"), [])
        left = P.open_list(self.led, "ADAS-1")
        self.assertEqual([(p["ref"], p["owner"]) for p in left], [("adas/adas-spec!159", P.ME)])

    def test_release_needs_tag(self):
        P.add(self.ctx, "ADAS-1", "release", "adas/adas-spec!159", "выпуск adas-spec", blocks=True)
        self.gl.states["adas/adas-spec!159"] = "merged"
        self.assertEqual(self.run_check()[0]["closed"], 0)  # влит, тега нет
        self.gl.tags["adas/adas-spec"] = ["v1.27.0"]
        self.assertEqual(self.run_check()[0]["closed"], 1)

    def test_answer_from_person(self):
        P.add(self.ctx, "ADAS-1", "answer", "ADAS-1", "ответ по порогу", who="ivan", blocks=True)
        self.comments = [{"at": time.time() + 5, "author": "Ivan Lyapin", "login": "ivan", "body": "порог 1.5"}]
        self.assertEqual(self.run_check()[0]["closed"], 1)

    def test_nudge_once_and_close_plan_steps(self):
        row = P.add(self.ctx, "ADAS-1", "review", "g/p!1", "ревьюер на g/p!1", who="daniil", blocks=True)
        rows = P.items(self.led, "ADAS-1")
        rows[0]["since"] -= 3 * 86400
        units.put(self.led, "ADAS-1", "open", {"items": rows})
        self.run_check()
        self.run_check()
        self.assertEqual(sum("⏳ 3 дн. ждём: ревьюер на g/p!1" in r for r in self.reports), 1)
        steps = P.steps(self.led, "ADAS-1")
        self.assertEqual([s["who"] for s in steps], ["другие", "я"])
        self.assertIn("напомнить daniil", steps[1]["what"])
        self.assertTrue(row)

    def test_old_wait_migrated(self):
        units.put(self.led, "ADAS-9", "wait", {"mrs": ["a/b!1"], "needs": "ждём мержа a/b!1"})
        with mock.patch("orchestrator.core.services.facts.packages", return_value={}):
            P1.select(self.ctx, None)
        self.assertEqual([p["ref"] for p in P.items(self.led, "ADAS-9")], ["a/b!1"])

    def test_needs_cleared(self):
        with mock.patch("orchestrator.core.services.facts.packages", return_value={}):
            TW.remember(self.ctx, "ADAS-1", "ждём a/b!1")
            TW.remember(self.ctx, "ADAS-1", "")
        self.assertEqual(units.get(self.led, "ADAS-1", "wait"), {})


if __name__ == "__main__":
    unittest.main()
