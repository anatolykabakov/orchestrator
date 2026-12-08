"""Открытые пункты (care/open_items): «к тебе» → пункт с правилом закрытия, шаги «до закрытия», демон делает свои,
напоминания, «висит» в дайджесте и «@qwen что висит»."""

import os
import tempfile
import time
import unittest
import unittest.mock
from types import SimpleNamespace

from orchestrator.agents.care.tickets import open_items as OI
from orchestrator.agents.care.tickets.open_items import checks as OIC, one as OI1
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
        return [OI1.check(self.ctx, it) for it in OI1.select(self.ctx, None)]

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
        OI1.check(self.ctx, {"unit": "ADAS-5"})
        self.assertEqual(self.led.work_items("queued"), [])  # шаг не взят
        old = [p for p in OI.items(self.led, "ADAS-5") if p["what"] == "сделай MR с паблишерами"][0]
        self.assertTrue(old.get("closed_at"))  # пересчёт «до закрытия»: у задачи MR — модельного шага больше нет

    def test_daemon_step_taken_when_jira_unreadable(self):
        OI.sync_steps(self.ctx, "ADAS-6", [{"who": "демон", "what": "x", "auto": True, "task": "x"}])

        def boom(jql, limit=1):
            raise ConnectionError("jira")

        self.ctx.services.jira = SimpleNamespace(search=boom)
        OI1.check(self.ctx, {"unit": "ADAS-6"})
        self.assertEqual(len(self.led.work_items("queued")), 1)  # не пересчитать — как раньше

    def test_no_daemon_step_right_after_task(self):
        wid = self.led.work_enqueue("task.resume", "ADAS-9@x", "{}")
        self.led.work_finish(wid, "done")
        OI.sync_steps(self.ctx, "ADAS-9", [{"who": "демон", "what": "x", "auto": True, "task": "x"}])
        OI1.check(self.ctx, {"unit": "ADAS-9"})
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
        OI1.check(ctx, {"unit": "ADAS-7"})
        self.assertEqual(self.led.work_items("queued"), [])

    def _step_wait(self, key):
        """ADAS-52487 04.12: шаг adcu ждёт сборки tlr своего MR; needs задачи — пин и заезд."""
        wid = self.led.work_enqueue("task.run", f"{key}#p1", "{}")
        self.led.work_finish(wid, "done")
        self.led._w("UPDATE work SET updated=1")
        OI.add(self.ctx, key, "build", "tlr@g/tlr", "сборка tlr в g/tlr!61", src="task", blocks=True)
        OI.add(self.ctx, key, "package", "tlr", "пин tlr в MR задачи", src="plan", blocks=True)
        OI.add(self.ctx, key, "ride", key, "заезд со сборкой, где есть фикс", src="plan", blocks=True)
        return [p for p in OI.open_list(self.led, key) if p["kind"] == "build"][0]

    def test_step_waiting_for_builds_resumes_despite_pin_and_ride(self):
        b = self._step_wait("ADAS-52487")
        OI.close(self.ctx, "ADAS-52487", b["id"], "сборка mr-61")
        self.assertTrue(OI.maybe_resume(self.ctx, "ADAS-52487", ["сборка mr-61"]))
        self.assertEqual([w["kind"] for w in self.led.work_items("queued")], ["task.resume"])

    def test_ride_still_blocks_after_resumed_run(self):
        b = self._step_wait("ADAS-52487")
        OI.close(self.ctx, "ADAS-52487", b["id"], "сборка mr-61")
        wid = self.led.work_enqueue("task.resume", "ADAS-52487@open:1", "{}")  # продолжение прошло
        self.led.work_finish(wid, "done")
        self.assertFalse(OI.maybe_resume(self.ctx, "ADAS-52487", ["мерж g/tlr!61"]))

    def _landable_plan(self, key):
        patch = os.path.join(tempfile.mkdtemp(), "p.patch")
        open(patch, "w").close()
        units.put(
            self.led,
            key,
            "plan",
            {
                "type": "feature",
                "steps": [{"repo": "g/tlr"}, {"repo": "g/adcu"}],
                "results": [
                    {"repo": "g/tlr", "status": "запушено", "mr": "g/tlr!61"},
                    {
                        "repo": "g/adcu",
                        "status": f"ждём сборку пакета: tlr не выпущен — не собираю; патч правки: {patch}",
                    },
                ],
            },
        )

    def test_build_wait_with_patch_queues_land_not_resume(self):
        b = self._step_wait("ADAS-52487")
        self._landable_plan("ADAS-52487")
        OI.close(self.ctx, "ADAS-52487", b["id"], "сборка mr-61")
        self.assertTrue(OI.maybe_resume(self.ctx, "ADAS-52487", ["сборка mr-61"]))
        self.assertEqual([w["kind"] for w in self.led.work_items("queued")], ["task.land"])
        self.assertFalse(OI.maybe_resume(self.ctx, "ADAS-52487", ["ещё раз"]))  # посадка уже стоит — не дублируем

    def test_land_job_polls_own_builds_and_skips_work(self):
        from unittest import mock

        from orchestrator.agents.care.tickets import task_land

        self._step_wait("ADAS-52487")
        self._landable_plan("ADAS-52487")
        other = self.led.work_enqueue("task.run", "ADAS-1#p", "{}")
        with mock.patch.dict(OIC.CHECKS, {"build": lambda *a: "сборка tlr/2.2.6-1-g0ebdd16@atom/mr-61"}):
            rows = task_land.take(self.ctx, None)
        self.assertEqual([(r["kind"], r["key"].split("@")[0]) for r in rows], [("task.land", "ADAS-52487")])
        self.assertEqual([w["id"] for w in self.led.work_items("queued")], [other])  # task.run — для work
        self.assertEqual(task_land.take(self.ctx, None), [])  # пункт закрыт, опрос не раньше POLL_S

    def test_fix_pipeline_keeps_target_out_while_build_awaited(self):
        from orchestrator.agents.care.mr.pipeline import rebase as P

        self._step_wait("ADAS-52487")
        mr = {"id": "g/tlr!61", "project": "g/tlr", "branch": "orc/ADAS-52487-x", "has_conflicts": True}
        gl = SimpleNamespace(is_behind=lambda mid: True)
        self.assertEqual(P.rebase_needed(self.ctx, gl, mr), "")
        self.assertEqual(P.rebase_needed(self.ctx, gl, {**mr, "id": "g/x!1", "project": "g/x"}), "конфликт с target")

    def test_package_from_needs_only_next_to_pin_word(self):
        from unittest import mock

        needs = "Порядок: MR1 (tlr) → MR4 (adcu, бампы). После MR4: проверка на бэге — replay гоняет ноды navigation"
        with (
            mock.patch("orchestrator.services.facts.packages", return_value={"tlr": "g/tlr", "navigation": "g/nav"}),
            mock.patch("orchestrator.agents.care.mr.dep_pin.task_packages", return_value=[]),
        ):
            OI.from_needs(self.ctx, "ADAS-8", needs)
        pk = sorted(p["ref"] for p in OI.open_list(self.led, "ADAS-8") if p["kind"] == "package")
        self.assertEqual(pk, ["tlr"])

    def test_what_hangs_in_orc_status(self):
        """«что висит» — модель отвечает по MCP orc_status (команды-регэкспа нет с 03.12)."""
        from orchestrator.agents.mcp.orc_state import status

        self.ctx.report("ADAS-1", "❗ к тебе: ответить Даниилу", once="mention:abc")
        self.assertIn("ответить Даниилу", "\n".join(OI.lines(self.led)))
        out = status("", self.led)
        self.assertIn("Висит (дн. · чей ход · что):", out)
        self.assertIn("ответить Даниилу", out.split("Висит (дн.")[1])


class TestStaleItems(unittest.TestCase):
    """04.12 «какие задачи можно закрыть»: хвосты прошлых ходов (сбои шагов, «ждём мерж» влитого MR) висели после
    мержа, чат им верил; закрытые в Jira тикеты — тоже."""

    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.mrs = {"ADAS-1": [], "ADAS-2": []}
        self.done = set()
        gl = SimpleNamespace(
            mrs_for_ticket=lambda key, state="opened": self.mrs.get(key, []),
            mr_state=lambda proj, iid: {"state": "opened"},
        )
        jira = SimpleNamespace(search=lambda jql, limit=20: [{"key": k} for k in sorted(self.done) if k in jql])
        self.ctx = Context(
            Settings({}), SimpleNamespace(gitlab=gl, jira=jira), self.led, Logger(quiet=True), dry_run=False, run_id="r"
        )

    def check(self):
        return {it["unit"]: OI1.check(self.ctx, it) for it in OI1.select(self.ctx, None)}

    def _open(self, unit):
        return sorted(p["what"] for p in OI.open_list(self.led, unit))

    def test_done_work_drops_tails_keeps_ride_and_steps(self):
        a = self.ctx
        OI.add(a, "ADAS-1", "note", "task:ADAS-1::adcu", "не сделано: lock не перегенерирован", owner="я", src="task")
        OI.add(a, "ADAS-1", "manual", "x1", "ступень 2 — отдельное задание", src="plan", blocks=True)
        OI.add(a, "ADAS-1", "ride_check", "rc_node", "заезд rc_node по чек-листу", owner="я", src="aw")
        OI.add(a, "ADAS-1", "step", "s1", "все MR влиты — перевести в Done", owner="я", src="close_plan")
        self.mrs["ADAS-1"] = [{"id": "g/adcu!2991", "state": "merged"}, {"id": "g/adcu!2989", "state": "closed"}]
        self.led.set_state("task_review.ADAS-1", '{"done": false, "gaps": []}')
        with unittest.mock.patch.object(OI1, "maybe_resume") as resume:
            self.check()
        resume.assert_not_called()  # работа сделана — не «дождались», задачу не продолжаем
        self.assertEqual(self._open("ADAS-1"), ["все MR влиты — перевести в Done", "заезд rc_node по чек-листу"])

    def test_gap_keeps_tails_but_waited_merged_mr_closes(self):
        a = self.ctx
        OI.add(a, "ADAS-2", "manual", "m1", "ревью и мерж adas-spec!163 (CI зелёный)", src="chat")
        OI.add(a, "ADAS-2", "merge", "25/sea!73", "мерж 25/sea!73", src="plan")
        OI.add(a, "ADAS-2", "note", "n1", "решение по правилу addon", owner="я", src="chat")
        OI.add(a, "ADAS-2", "note", "b1", "пин на сборку закрытого без мержа appware!375", owner="я", src="bump-closed")
        self.mrs["ADAS-2"] = [
            {"id": "adas/adas-spec!163", "state": "merged"},
            {"id": "a/appware!378", "state": "merged"},
            {"id": "a/appware!375", "state": "closed"},
        ]
        self.led.set_state("task_review.ADAS-2", '{"done": false, "gaps": [{"missing": "сброс дедупа"}]}')
        self.check()
        # закрытый без мержа MR — не «дождались»: пункт остаётся
        self.assertEqual(
            self._open("ADAS-2"),
            ["мерж 25/sea!73", "пин на сборку закрытого без мержа appware!375", "решение по правилу addon"],
        )

    def test_analysis_done_drops_conditional_wait(self):
        """04.12 ADAS-55514: задача-анализ — MR влиты, выводы полные; «Фиксы (если вердикт «нет»)…» висел блокирующим
        manual 9 дн. Новые условия плана — заметка без блокировки; старый manual закрывается."""
        needs = "Фиксы (если вердикт «нет») — отдельными MR после шага 5: правки порядка/часов — в adas/bag-player-cpp"
        units.put(self.led, "ADAS-1", "plan", {"type": "analysis", "steps": []})
        OI.from_needs(self.ctx, "ADAS-1", needs)
        (p,) = OI.open_list(self.led, "ADAS-1")
        self.assertEqual((p["kind"], p["blocks"]), ("note", False))
        OI.add(self.ctx, "ADAS-2", "manual", "m9", needs, src="plan", blocks=True)  # заведённый до правила
        self.assertIn("условие плана", OI.check_one(self.ctx, "ADAS-2", OI.open_list(self.led, "ADAS-2")[0]))
        OI.add(self.ctx, "ADAS-1", "manual", "x1", "согласовать формат с Иваном", src="plan", blocks=True)
        self.mrs["ADAS-1"] = [{"id": "adas/replay!75", "state": "merged"}, {"id": "adas/bpc!132", "state": "merged"}]
        units.put(self.led, "ADAS-1", "analysis", {"complete": True, "missing": [], "contradictions": []})
        self.assertEqual(
            set(OIC.stale(self.ctx, "ADAS-1").values()), {"работа сделана: MR задачи влиты, выводы анализа полные"}
        )

    def test_closed_ticket_drops_everything(self):
        OI.add(self.ctx, "ADAS-1", "ride_check", "rc_node", "заезд rc_node по чек-листу", owner="я", src="aw")
        OI.add(self.ctx, "ADAS-1", "step", "s1", "перевести в Done", owner="я", src="close_plan")
        self.done = {"ADAS-1"}
        self.assertTrue(self.check()["ADAS-1"]["ticket_done"])
        self.assertEqual(OI.open_list(self.led, "ADAS-1"), [])

    def test_close_plan_lines_show_live_waits(self):
        from orchestrator.agents.care.tickets import close_plan

        OI.add(self.ctx, "ADAS-2", "manual", "m1", "ревью и мерж adas-spec!163", src="chat")
        steps = [{"who": "я", "what": "назначить ревьюера"}] + OI.steps(self.led, "ADAS-2")
        units.put(self.led, "ADAS-2", "close", {"steps": steps})
        self.assertIn("ждём: ревью и мерж adas-spec!163", "\n".join(close_plan.lines(self.led, "ADAS-2")))
        self.mrs["ADAS-2"] = [{"id": "adas/adas-spec!163", "state": "merged"}]
        self.led.set_state("task_review.ADAS-2", '{"gaps": [{"missing": "x"}]}')
        self.check()
        out = "\n".join(close_plan.lines(self.led, "ADAS-2"))
        self.assertNotIn("adas-spec!163", out)  # снимок плана ещё старый — «ждём» из пунктов сейчас
        self.assertIn("[я] назначить ревьюера", out)


if __name__ == "__main__":
    unittest.main()
