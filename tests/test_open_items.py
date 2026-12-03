"""Открытые пункты (care/open_items): «к тебе» → пункт с правилом закрытия, шаги «до закрытия», демон делает свои,
напоминания, «висит» в дайджесте и «@qwen что висит»."""

import os
import tempfile
import time
import unittest
from types import SimpleNamespace

from orchestrator.agents.care.tickets import open_items as OI
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import units

MR = {
    "id": "adas/claude-plugins!8",
    "branch": "orc/ADAS-54905",
    "title": "ADAS-54905: правки",
    "web_url": "https://gl/8",
}


class _Gl:
    def __init__(self):
        self.threads = [{"id": "602b", "last_voice": "peter"}]
        self.state = {"state": "opened", "sha": "aaa"}
        self.ci_status = "failed"

    def mr_state(self, proj, iid):
        return self.state

    def unresolved_threads(self, mid):
        return self.threads

    def ci(self, mid):
        return {"status": self.ci_status}


class TestOpenItems(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.gl = _Gl()
        self.ctx = Context(
            Settings({}),
            SimpleNamespace(gitlab=self.gl, jira=SimpleNamespace()),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def check(self):
        return [OI.check(self.ctx, it) for it in OI.select(self.ctx, None)]

    def test_to_you_becomes_item_and_closes_by_rule(self):
        self.ctx.report(
            MR,
            "❗ к тебе: [коммент peter](https://gl/8#note_1) — уточнить оговорку про appware",
            once="fc:adas/claude-plugins!8#602b:1185220",
        )
        self.ctx.report(MR, "❗ к тебе: CI падает и после 2 перезапусков", once="fp:adas/claude-plugins!8@abc:ci")
        rows = OI.open_list(self.led, "ADAS-54905")
        self.assertEqual(
            sorted((p["kind"], p["ref"], p["owner"]) for p in rows),
            [("mr_ci", "adas/claude-plugins!8", "я"), ("thread", "adas/claude-plugins!8#602b", "я")],
        )
        self.assertEqual(self.check()[0]["closed"], 0)
        self.gl.threads = [{"id": "602b", "last_voice": "ai:chat"}]  # ассистент ответил в треде
        self.gl.ci_status = "success"
        self.assertEqual(self.check()[0]["closed"], 2)
        self.assertEqual(OI.open_list(self.led, "ADAS-54905"), [])

    def test_ride_escalation_closes_when_that_ride_is_over(self):
        # ADAS-52774: «не докинул в test/2026.47.3» висело «твой ход» и после того, как накат прошёл
        from unittest import mock

        self.ctx.report(
            "ADAS-52774",
            "❗ к тебе: ADAS-52774 не докинул в test/2026.47.3: CI красный",
            once="ride:2026.47.3:ADAS-52774",
        )
        OI.add(self.ctx, "ADAS-52774", "note", "ride:2026.47.2:ADAS-52774", "старый пункт до правила", owner=OI.ME)
        rows = OI.open_list(self.led, "ADAS-52774")
        self.assertIn(("ride_round", "2026.47.3"), [(p["kind"], p["ref"]) for p in rows])
        with mock.patch("orchestrator.agents.care.ride.ride_bot.latest_post", return_value={"version": "2026.47.3"}):
            self.assertEqual(self.check()[0]["closed"], 1)  # идёт этот накат — открыт; старый note закрылся
        with mock.patch("orchestrator.agents.care.ride.ride_bot.latest_post", return_value={"version": "2026.47.4"}):
            self.assertEqual(self.check()[0]["closed"], 1)
        self.assertEqual(OI.open_list(self.led, "ADAS-52774"), [])

    def test_steps_sync_and_daemon_runs_twice_then_me(self):
        steps = [
            {"who": "демон", "what": "дополни вывод реплеем", "auto": True, "task": "реплей окна"},
            {"who": "я", "what": "назначить ревьюера на !159"},
        ]
        OI.sync_steps(self.ctx, "ADAS-7", steps)
        self.assertEqual(sorted(p["owner"] for p in OI.open_list(self.led, "ADAS-7")), ["демон", "я"])
        self.check()
        q = self.led.work_items("queued")
        self.assertEqual([(w["kind"], w["key"].split("@")[0]) for w in q], [("task.resume", "ADAS-7")])
        self.assertIn("сделай шаг до закрытия: реплей окна", q[0]["payload"])
        for w in q:
            self.led.work_finish(w["id"], "done")
        self.led._w("UPDATE work SET updated=0")  # попытка была давно (не «только что закончилась»)
        rows = OI.items(self.led, "ADAS-7")
        for p in rows:
            p["tried_at"] = 0
        units.put(self.led, "ADAS-7", "open", {"items": rows})
        self.check()  # вторая попытка
        rows = OI.items(self.led, "ADAS-7")
        for p in rows:
            p["tried_at"] = 0
        units.put(self.led, "ADAS-7", "open", {"items": rows})
        for w in self.led.work_items("queued"):
            self.led.work_finish(w["id"], "done")
        self.led._w("UPDATE work SET updated=0")
        self.check()  # попыток 2 — шаг переходит ко мне
        daemon = [p for p in OI.items(self.led, "ADAS-7") if "реплеем" in p["what"]][0]
        self.assertEqual(daemon["owner"], "я")
        OI.sync_steps(self.ctx, "ADAS-7", [])  # шаги исчезли из «до закрытия» — закрыты
        self.assertEqual([p for p in OI.open_list(self.led, "ADAS-7") if p["kind"] == "step"], [])

    def test_hanging_lines_and_note_expiry(self):
        self.ctx.report("ADAS-1", "❗ к тебе: задача не доделана", once="task:ADAS-1:x:y")
        rows = OI.items(self.led, "ADAS-1")
        rows[0]["since"] -= 3 * 86400
        units.put(self.led, "ADAS-1", "open", {"items": rows})
        ln = OI.lines(self.led)
        self.assertTrue(ln[0].startswith("- 3 дн. · я · [ADAS-1]"))
        rows[0]["since"] -= 20 * 86400
        units.put(self.led, "ADAS-1", "open", {"items": rows})
        self.check()
        self.assertEqual(OI.open_list(self.led, "ADAS-1"), [])  # без проверки — истёк

    def test_daemon_step_replans_first_and_skips_done(self):
        # 01.12 ADAS-55754: шаг «сделай MR» из плана до MR — MR !440 уже открыт, open-items взял шаг снова
        OI.sync_steps(
            self.ctx,
            "ADAS-5",
            [{"who": "демон", "what": "сделай MR с паблишерами", "auto": True, "task": "сделай MR с паблишерами"}],
        )
        mr = {"id": "g/pn!440", "title": "ADAS-5: паблишеры", "web_url": "https://gl/440", "branch": "orc/ADAS-5"}
        self.gl.mrs_for_ticket = lambda key: [mr]
        self.gl.get_mr = lambda mid: mr
        self.gl.mr_signals = lambda m: {"reviewers": 1, "approved": 0, "approvals_required": 1}
        self.ctx.services.jira = SimpleNamespace(
            search=lambda jql, limit=1: [
                {"key": "ADAS-5", "summary": "паблишеры", "status": "В работе", "updated": "x"}
            ]
        )
        OI.check(self.ctx, {"unit": "ADAS-5"})
        self.assertEqual(self.led.work_items("queued"), [])  # шаг не взят
        old = [p for p in OI.items(self.led, "ADAS-5") if p["what"] == "сделай MR с паблишерами"][0]
        self.assertTrue(old.get("closed_at"))  # пересчёт «до закрытия»: у задачи MR — модельного шага больше нет

    def test_daemon_step_taken_when_jira_unreadable(self):
        OI.sync_steps(self.ctx, "ADAS-6", [{"who": "демон", "what": "x", "auto": True, "task": "x"}])

        def boom(jql, limit=1):
            raise ConnectionError("jira")

        self.ctx.services.jira = SimpleNamespace(search=boom)
        OI.check(self.ctx, {"unit": "ADAS-6"})
        self.assertEqual(len(self.led.work_items("queued")), 1)  # не пересчитать — как раньше

    def test_no_daemon_step_right_after_task(self):
        wid = self.led.work_enqueue("task.resume", "ADAS-9@x", "{}")
        self.led.work_finish(wid, "done")
        OI.sync_steps(self.ctx, "ADAS-9", [{"who": "демон", "what": "x", "auto": True, "task": "x"}])
        OI.check(self.ctx, {"unit": "ADAS-9"})
        self.assertEqual(self.led.work_items("queued"), [])

    def test_daemon_steps_off_by_autonomy(self):
        ctx = Context(
            Settings({"autonomy": {"self_steps": {"other": "ask"}}}),
            self.ctx.services,
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r2",
        )
        OI.sync_steps(ctx, "ADAS-7", [{"who": "демон", "what": "x", "auto": True, "task": "x"}])
        OI.check(ctx, {"unit": "ADAS-7"})
        self.assertEqual(self.led.work_items("queued"), [])

    def test_what_hangs_in_orc_status(self):
        """«что висит» — модель отвечает по MCP orc_status (команды-регэкспа нет с 03.12)."""
        from orchestrator.agents.mcp.orc_state import status

        self.ctx.report("ADAS-1", "❗ к тебе: ответить Даниилу", once="mention:abc")
        self.assertIn("ответить Даниилу", "\n".join(OI.lines(self.led)))
        out = status("", self.led)
        self.assertIn("Висит (дн. · чей ход · что):", out)
        self.assertIn("ответить Даниилу", out.split("Висит (дн.")[1])


if __name__ == "__main__":
    unittest.main()
