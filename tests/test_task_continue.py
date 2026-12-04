"""Продолжение задачи без нового плана (agents/task.continuation): «продолжи» / «пробуй» по тикету, который не менялся,
идёт по прошлому плану — незапушенные шаги, сохранённый патч правки кладёт код, проверяемый блокер — без модели.
26.11 ADAS-55566: три сообщения @qwen — три плана по 3–4 мин на одну и ту же задачу."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents import task as T
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import units
from orchestrator.tests._task_patch import patch_task

KEY = "ADAS-1"
TK = {"key": KEY, "summary": "перенос rc", "description": "в отдельную репу", "comments": []}


def _git(wt, *a):
    subprocess.run(["git", "-C", wt, *a], check=True, capture_output=True)


class ContinuationTest(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.ctx = Context(
            settings=Settings({}), services=SimpleNamespace(), ledger=self.ledger, log=Logger(quiet=True), dry_run=False
        )
        self.patch = os.path.join(tempfile.mkdtemp(), "oc-taskred-ADAS-1-r1-rc.patch")
        open(self.patch, "w").write("diff\n")
        self.steps = [
            {"n": 1, "repo": "g/rc", "action": "пакет rc", "test": "", "title": "rc"},
            {"n": 2, "repo": "g/adcu", "action": "внешний пакет", "test": "", "title": "adcu"},
        ]

    def _save(self, results, sig=None, **plan):
        units.put(
            self.ledger,
            KEY,
            "plan",
            {
                "type": "feature",
                "context": "факты",
                "steps": self.steps,
                "needs": "",
                "results": results,
                "sig": sig or T._task_sig(TK),
                **plan,
            },
        )

    def test_sig_ignores_assistant_replies_not_authors(self):
        bot = {**TK, "comments": [{"author": "me", "body": "🤖: итог задачи\n\n_Ответ подготовлен: task_"}]}
        human = {**TK, "comments": [{"author": "me", "body": "сделай без adcu"}]}
        self.assertEqual(T._task_sig(TK), T._task_sig(bot))  # свой итог в тикет — не изменение задачи
        self.assertNotEqual(T._task_sig(TK), T._task_sig(human))  # комментарий человека — изменение, автор не важен
        robot = {
            **TK,
            "comments": [
                {
                    "author": "GitLab Robot",
                    "body": "[Anatoly Kabakov|https://gl/a] mentioned this issue in [a commit of g/tsr|https://gl/c]:"
                    "{quote}Merge branch 'master' into orc/ADAS-1{quote}",
                }
            ],
        }
        self.assertEqual(T._task_sig(TK), T._task_sig(robot))  # след моего пуша — не изменение задачи

    def test_pending_steps_with_saved_patch(self):
        self._save(
            [
                {"repo": "g/rc", "status": f"нет verify для g/rc (config/verify) — не пушу; патч правки: {self.patch}"},
                {"repo": "g/adcu", "status": "запушено", "mr": "g/adcu!7"},
            ]
        )
        plan = T.continuation(self.ctx, KEY, T._task_sig(TK))
        self.assertTrue(plan["continued"])
        self.assertEqual([(s["repo"], s["i"], s["patch"]) for s in plan["steps"]], [("g/rc", 0, self.patch)])
        self.assertEqual(plan["context"], "факты")

    def test_replan_when_task_changed_or_asked_or_nothing_left(self):
        self._save([{"repo": "g/rc", "status": "нет чекаута"}, {"repo": "g/adcu", "status": "сборка красная"}])
        self.assertIsNone(T.continuation(self.ctx, KEY, "другой"))  # тикет поменялся
        self.assertIsNone(T.continuation(self.ctx, KEY, T._task_sig(TK), change=True))  # просьба меняет задачу
        self._save([{"repo": "g/rc", "mr": "g/rc!1", "status": "запушено"}, {"repo": "g/adcu", "status": "запушено"}])
        self.assertIsNone(T.continuation(self.ctx, KEY, T._task_sig(TK)))  # всё запушено
        self._save(
            [{"repo": "g/rc", "status": "нет чекаута"}, {"repo": "g/adcu", "status": "нет чекаута"}], type="analysis"
        )
        self.assertIsNone(T.continuation(self.ctx, KEY, T._task_sig(TK)))
        units.put(self.ledger, KEY, "plan", {"type": "feature", "steps": self.steps})  # план до итогов по шагам
        self.assertIsNone(T.continuation(self.ctx, KEY, T._task_sig(TK)))

    def test_missing_patch_file_is_not_offered(self):
        self._save(
            [
                {"repo": "g/rc", "status": "сборка красная — не пушу; патч правки: /нет/такого.patch"},
                {"repo": "g/adcu", "status": "запушено", "mr": "g/adcu!7"},
            ]
        )
        self.assertEqual(T.continuation(self.ctx, KEY, T._task_sig(TK))["steps"][0]["patch"], "")

    def test_still_blocked_by_verify(self):
        st = {"repo": "g/rc", "last": "нет verify для g/rc (config/verify) — не пушу"}
        with mock.patch("orchestrator.services.vcs.repo.build_configured", return_value=False):
            self.assertIn("всё ещё нет verify", T.still_blocked(self.ctx, st))
        with mock.patch("orchestrator.services.vcs.repo.build_configured", return_value=True):
            self.assertEqual(T.still_blocked(self.ctx, st), "")
        self.assertEqual(T.still_blocked(self.ctx, {"repo": "g/rc", "last": "сборка красная"}), "")

    def test_remember_merges_continued_results(self):
        self._save(
            [{"repo": "g/rc", "status": "нет verify"}, {"repo": "g/adcu", "status": "lock не перегенерировался"}]
        )
        plan = T.continuation(self.ctx, KEY, T._task_sig(TK))
        rc = {**plan["steps"][0], "status": "запушено", "mr": "g/rc!1"}
        T._remember_plan(self.ctx, KEY, plan, [rc], T._task_sig(TK))
        saved = units.get(self.ledger, KEY, "plan")
        self.assertEqual(saved["results"][0], {"repo": "g/rc", "status": "запушено", "mr": "g/rc!1"})
        self.assertEqual(saved["results"][1]["status"], "lock не перегенерировался")  # чужой шаг не тронут
        self.assertEqual(len(saved["steps"]), 2)  # полный план, а не только продолженные шаги
        self.assertEqual(saved["context"], "факты")

    def test_apply_saved_patch_without_model(self):
        wt = tempfile.mkdtemp(prefix="cont_")
        _git(wt, "init", "-q")
        open(os.path.join(wt, "a.cpp"), "w").write("v1\n")
        _git(wt, "add", "-A")
        _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        open(os.path.join(wt, "a.cpp"), "w").write("v2\n")
        open(os.path.join(wt, "new.h"), "w").write("x\n")
        patch = os.path.join(tempfile.mkdtemp(), "p.patch")
        T.save_patch(wt, patch)
        T._discard(wt)
        steps = [{"repo": "g/rc", "patch": patch}, {"repo": "g/x", "patch": patch}]
        applied = T._apply_saved(steps, {"g/rc": (wt, "b", ""), "g/x": ("", "", "")})
        self.assertEqual(applied, {"g/rc": patch})  # без чекаута — не трогаем
        self.assertEqual(open(os.path.join(wt, "a.cpp")).read(), "v2\n")
        self.assertTrue(os.path.exists(os.path.join(wt, "new.h")))
        T._discard(wt)
        open(os.path.join(wt, "a.cpp"), "w").write("другое\n")
        _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "drift")
        self.assertEqual(T._apply_saved(steps[:1], {"g/rc": (wt, "b", "")}), {})  # не лёг — модели с подсказкой
        self.assertEqual(open(os.path.join(wt, "a.cpp")).read(), "другое\n")

    def test_task_one_continues_without_plan_turn(self):
        self._save(
            [
                {"repo": "g/rc", "status": f"нет verify — не пушу; патч правки: {self.patch}"},
                {"repo": "g/adcu", "status": "запушено", "mr": "g/adcu!7"},
            ]
        )
        seen = {}

        def implement(ctx, key, plan, sid, eng):
            seen["steps"] = plan["steps"]
            seen["context"] = plan["context"]
            return [{**plan["steps"][0], "status": "запушено", "mr": "g/rc!1"}], sid

        jira = SimpleNamespace(add_comment=lambda *a: None)
        self.ctx.services = SimpleNamespace(jira=jira)
        with (
            patch_task("_ticket", return_value=dict(TK)),
            patch_task("plan_turn", side_effect=AssertionError("план заново")),
            patch_task("implement", side_effect=implement),
            patch_task("engine", return_value=SimpleNamespace(name="opencode")),
            patch_task("task_session", return_value="ses_1"),
            patch_task("save_session"),
            patch_task("_prefetch_bags", return_value=[]),
            patch_task("_bag_passports", return_value=""),
            patch_task("recap", return_value=""),
            patch_task("own_last_comment", return_value=""),
            mock.patch.object(self.ctx, "report"),
            mock.patch("orchestrator.services.vcs.repo.build_configured", return_value=True),
        ):
            out = T._task_one(self.ctx, {"id": KEY, "request": "продолжи"})
        self.assertEqual([s["repo"] for s in seen["steps"]], ["g/rc"])
        self.assertIn("Просьба владельца сейчас: продолжи", seen["context"])
        self.assertEqual(out["opened"], 1)
        self.assertEqual(units.get(self.ledger, KEY, "plan")["results"][0]["mr"], "g/rc!1")


class LandOnlyTest(unittest.TestCase):
    """04.12 ADAS-52487: отложенный шаг «ждём сборку» садится по патчу — без бэгов, плана и правки моделью."""

    setUp = ContinuationTest.setUp
    _save = ContinuationTest._save

    def _wait(self):
        self._save(
            [
                {"repo": "g/rc", "status": "запушено", "mr": "g/rc!1"},
                {
                    "repo": "g/adcu",
                    "status": f"ждём сборку пакета: rc/1.0@atom/stable не выпущен; патч правки: {self.patch}",
                },
            ]
        )

    def _run(self, implement):
        self.ctx.services = SimpleNamespace(jira=SimpleNamespace(add_comment=lambda *a: None))
        with (
            patch_task("_ticket", return_value=dict(TK)),
            patch_task("plan_turn", side_effect=AssertionError("план заново")),
            patch_task("implement", side_effect=implement),
            patch_task("engine", return_value=SimpleNamespace(name="opencode")),
            patch_task("task_session", return_value="ses_1"),
            patch_task("save_session"),
            patch_task("_prefetch_bags", side_effect=AssertionError("бэги при посадке")),
            patch_task("recap", return_value=""),
            patch_task("own_last_comment", return_value=""),
            mock.patch.object(self.ctx, "report"),
        ):
            return T._task_one(self.ctx, {"id": KEY, "request": "дождались", "source": "auto", "land_only": True})

    def test_landable_only_for_build_wait_with_patch(self):
        self._wait()
        self.assertTrue(T.landable(self.ledger, KEY))
        self._save([{"repo": "g/rc", "status": "запушено", "mr": "g/rc!1"}, {"repo": "g/adcu", "status": "красная"}])
        self.assertFalse(T.landable(self.ledger, KEY))

    def test_land_only_uses_saved_plan(self):
        self._wait()
        seen = {}

        def implement(ctx, key, plan, sid, eng):
            seen["steps"] = [(s["repo"], s["patch"]) for s in plan["steps"]]
            return [{**plan["steps"][0], "status": "запушено", "mr": "g/adcu!9"}], sid

        out = self._run(implement)
        self.assertEqual(seen["steps"], [("g/adcu", self.patch)])
        self.assertEqual(out["opened"], 1)

    def test_land_only_falls_back_to_resume_when_task_changed(self):
        self._wait()
        units.put(self.ledger, KEY, "plan", {**units.get(self.ledger, KEY, "plan"), "sig": "другая"})
        out = self._run(lambda *a: self.fail("посадка по устаревшему плану"))
        self.assertEqual(out["fallback"], "task.resume")
        self.assertEqual([w["kind"] for w in self.ledger.work_items("queued")], ["task.resume"])


class ChatChangeFlagTest(unittest.TestCase):
    def test_do_change_survives_parsing(self):
        from orchestrator.agents.inbox import mm

        text = 'ок\n```json\n{"actions": [{"do": "ADAS-1", "change": true}]}\n```'
        _, acts, broken = mm.actions(text)
        self.assertFalse(broken)
        self.assertEqual(acts, [{"do": "ADAS-1", "change": True}])
        _, acts, _ = mm.actions('```json\n{"actions": [{"do": "ADAS-1"}]}\n```')
        self.assertEqual(acts, [{"do": "ADAS-1"}])


if __name__ == "__main__":
    unittest.main()
