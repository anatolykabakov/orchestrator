"""agents/ci/dep_pin: stable-пин на невыпущенную версию пакета → пин на сборку MR пакета из той же задачи (ADAS-55566:
adcu ставил rc/1.0.0@atom/stable без тега — lock не собрался, хотя rc!1 уже опубликовал rc@atom/mr-1)."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.ci import dep_pin
from orchestrator.core.errors import Later

from orchestrator.agents import open_items
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import FakeGitlab

PKGS = {
    "rc": "adas/software/rc",
    "appware": "adas/software/appware",
    "navigation": "g/navigation",
    "tsr": "g/tsr",
    "sea": "g/sea",
}
HEAD = """
        self.requires("rc/0.0.0@atom/adcu")
        self.requires("appware/[^2.7.0]@atom/stable")
        self.requires("tsr/2.3.6@atom/stable")
        self.requires("sea/0.0.27@atom/stable")
        self.requires("ldw/0.2.0@atom/mr-29")
"""
# правка: rc → stable будущего релиза, navigation добавлен (выпущен тегом), sea поднят до выпущенного (тег без пайплайна);
# tsr не тронут — его тега «не видно», но пин уже стоял
CONANFILE = HEAD.replace("rc/0.0.0@atom/adcu", "rc/1.0.0@atom/stable").replace("sea/0.0.27", "sea/0.0.28") + (
    '        self.requires("navigation/0.16.0@atom/stable")\n'
)
RC_MR = {
    "id": "adas/software/rc!1",
    "project": "adas/software/rc",
    "title": "ADAS-55566: Перенос rc-ноды",
    "branch": "orc/ADAS-55566",
    "published": [{"ref": "rc/0.0.0-1-g46fe766@atom/mr-1"}],
}


class DepPinTest(unittest.TestCase):
    def setUp(self):
        self.wt = tempfile.mkdtemp(prefix="dep_")
        os.makedirs(os.path.join(self.wt, "conan"))
        path = os.path.join(self.wt, "conan", "conanfile.py")
        with open(path, "w") as f:
            f.write(HEAD)
        for cmd in (
            ["init", "-q"],
            ["add", "-A"],
            ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
        ):
            subprocess.run(["git", "-C", self.wt, *cmd], check=True, capture_output=True)
        with open(path, "w") as f:
            f.write(CONANFILE)
        self.gl = FakeGitlab([RC_MR])
        self.gl.tag_pubs = {
            ("g/navigation", "v0.16.0"): {"status": "success", "refs": ["navigation/0.16.0@atom/stable"]}
        }
        self.gl.tag_names = {"g/sea": {"v0.0.28"}}  # тег есть, пайплайн тега удалён по сроку
        self.ctx = Context(
            settings=Settings({}),
            services=SimpleNamespace(gitlab=self.gl, jira=None),
            ledger=Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3")),
            log=Logger(quiet=True),
            dry_run=False,
        )
        self.pk = mock.patch.object(dep_pin, "packages", return_value=PKGS)
        self.pk.start()
        self.addCleanup(self.pk.stop)

    def _conanfile(self):
        return open(os.path.join(self.wt, "conan", "conanfile.py")).read()

    def test_only_unreleased_stable_pins(self):
        got = [(u.name, u.ver) for u in dep_pin.unreleased(self.ctx, self.wt)]
        # navigation выпущен тегом, appware — диапазон, ldw — уже сборка MR
        self.assertEqual(got, [("rc", "1.0.0")])

    def test_repin_to_task_mr_build(self):
        notes, waiting = dep_pin.repin(self.ctx, "ADAS-55566", self.wt)
        self.assertEqual(waiting, [])
        self.assertIn('"rc/0.0.0-1-g46fe766@atom/mr-1"', self._conanfile())
        self.assertIn('"navigation/0.16.0@atom/stable"', self._conanfile())  # выпущенное не трогаем
        self.assertIn("adas/software/rc!1", notes[0])

    def test_waits_without_build_or_task_mr(self):
        self.gl.mrs[0]["published"] = []
        _, waiting = dep_pin.repin(self.ctx, "ADAS-55566", self.wt)
        self.assertEqual([(u.name, mr) for u, mr in waiting], [("rc", "adas/software/rc!1")])
        self.assertIn('"rc/1.0.0@atom/stable"', self._conanfile())  # пин не тронут
        _, waiting = dep_pin.repin(self.ctx, "ADAS-99999", self.wt)  # MR пакета не по этой задаче — не наш, не ждём
        self.assertEqual(waiting, [])

    def test_build_prereq_closes_when_published(self):
        p = {"kind": "build", "ref": "rc@adas/software/rc"}
        self.gl.mrs[0]["published"] = []
        self.assertEqual(open_items.check_one(self.ctx, "ADAS-55566", p), "")
        self.gl.mrs[0]["published"] = [{"ref": "rc/0.0.0-2-gc81bff8@atom/mr-1"}]
        self.assertIn("rc/0.0.0-2-gc81bff8@atom/mr-1", open_items.check_one(self.ctx, "ADAS-55566", p))

    NEEDS = (
        "Шаг adcu_soc_sw начинается только после мержа rc!1, тега v1.0.0 и публикации rc/1.0.0@atom/stable "
        "(тегов в репе сейчас нет)"
    )

    def test_wait_on_task_package(self):
        self.assertEqual(
            dep_pin.task_packages(self.ctx, "ADAS-55566", self.NEEDS),
            [("rc", "adas/software/rc", "adas/software/rc!1")],
        )
        self.assertEqual(dep_pin.task_packages(self.ctx, "ADAS-55566", "ждём ответа Ивана про rc"), [])  # не мерж/тег
        cut = "Шаг adcu_soc_sw (п.2–4 тикета: удаление app/atom/rc, пин rc/1.0.0@atom/stable, полный откат export_inrep"
        self.assertEqual(
            len(dep_pin.task_packages(self.ctx, "ADAS-55566", cut)), 1
        )  # обрезан до «мержа», но stable-пин
        self.assertEqual(dep_pin.task_packages(self.ctx, "ADAS-1", self.NEEDS), [])  # MR rc не этой задачи
        self.assertIn("rc/0.0.0-1-g46fe766@atom/mr-1", dep_pin.built_dependency(self.ctx, "ADAS-55566", self.NEEDS))
        self.gl.mrs[0]["published"] = []
        self.assertEqual(dep_pin.built_dependency(self.ctx, "ADAS-55566", self.NEEDS), "")

    def test_needs_become_build_prereq_not_manual(self):
        open_items.from_needs(self.ctx, "ADAS-55566", self.NEEDS)
        kinds = [(p["kind"], p["ref"]) for p in open_items.open_list(self.ctx.ledger, "ADAS-55566")]
        self.assertIn(("build", "rc@adas/software/rc"), kinds)
        self.assertNotIn("manual", [k for k, _ in kinds])

    def test_pipeline_event_resumes_waiting_task(self):
        from orchestrator.agents.events import handlers

        open_items.add(self.ctx, "ADAS-55566", "manual", "9e143ef9", self.NEEDS[:200], blocks=True)
        self.ctx.report = lambda *a, **k: None
        out = handlers.resume_on_build(self.ctx, {"unit": "ADAS-55566", "payload": {}})
        self.assertIn("продолжение задачи в очереди", out)
        self.assertEqual(open_items.open_list(self.ctx.ledger, "ADAS-55566"), [])
        work = self.ctx.ledger.work_items("queued")
        self.assertEqual([w["kind"] for w in work], ["task.resume"])

    # --- ревью 26.11 ---------------------------------------------------------------------------------------------
    def test_no_rewait_after_build_came(self):
        """п.6: needs пишутся в конце каждого прогона — закрытый build заводился заново → закрывался → resume → план."""
        from orchestrator.agents.task import wait as task_wait

        task_wait.remember(self.ctx, "ADAS-55566", self.NEEDS)
        p = next(p for p in open_items.open_list(self.ctx.ledger, "ADAS-55566") if p["kind"] == "build")
        open_items.close(self.ctx, "ADAS-55566", p["id"], "сборка есть")
        task_wait.remember(self.ctx, "ADAS-55566", self.NEEDS)  # следующий прогон с теми же needs
        self.assertEqual([q["kind"] for q in open_items.open_list(self.ctx.ledger, "ADAS-55566")], [])

    def test_no_wait_when_head_already_built(self):
        """09.12 ADAS-56112: сборка с текущего head уже есть — пункт не заводим (иначе закрылся бы сразу → resume →
        те же needs → по кругу); после push нового head — ждём снова."""
        self.gl.mrs[0]["sha"] = "46fe766aaaa"
        open_items.from_needs(self.ctx, "ADAS-55566", self.NEEDS)
        self.assertNotIn("build", [p["kind"] for p in open_items.open_list(self.ctx.ledger, "ADAS-55566")])
        self.gl.mrs[0]["sha"] = "0123456bbbb"  # новый head, его сборки ещё нет
        open_items.from_needs(self.ctx, "ADAS-55566", self.NEEDS)
        self.assertIn("build", [p["kind"] for p in open_items.open_list(self.ctx.ledger, "ADAS-55566")])

    def test_new_needs_wait_again(self):
        """27.11 (ревью): новые needs (фикс v2) — то же ожидание (сборка пакета) снова пункт, а не тишина."""
        from orchestrator.agents.task import wait as task_wait

        task_wait.remember(self.ctx, "ADAS-55566", self.NEEDS)
        p = next(p for p in open_items.open_list(self.ctx.ledger, "ADAS-55566") if p["kind"] == "build")
        open_items.close(self.ctx, "ADAS-55566", p["id"], "сборка есть")
        task_wait.remember(self.ctx, "ADAS-55566", self.NEEDS + " (после фикса v2)")
        self.assertIn("build", [q["kind"] for q in open_items.open_list(self.ctx.ledger, "ADAS-55566")])

    def test_release_not_waited_for_task_package_mr(self):
        """п.15: «мержа adas/software/rc!1 и тега» — не release (до тега), а build (сборка MR)."""
        open_items.from_needs(
            self.ctx, "ADAS-55566", "ждём мержа adas/software/rc!1 и тега v1.0.0 → rc/1.0.0@atom/stable"
        )
        self.assertEqual([q["kind"] for q in open_items.open_list(self.ctx.ledger, "ADAS-55566")], ["build"])

    def test_build_closes_when_package_mr_gone(self):
        """п.14: MR пакета влили раньше, чем дождались сборки, — пункт не висит вечно."""
        self.gl.mrs.clear()
        self.assertIn(
            "больше не открыт",
            open_items.check_one(self.ctx, "ADAS-55566", {"kind": "build", "ref": "rc@adas/software/rc"}),
        )

    def test_manual_needs_stable_pin(self):
        """п.16: упоминание пакета + «мерж» — не повод закрыть ожидание человека."""
        self.assertEqual(
            dep_pin.built_dependency(self.ctx, "ADAS-55566", "ждём ответа Ивана по формату rc, потом мерж"), ""
        )

    def test_ticket_key_whole_word(self):
        """п.10: ADAS-5556 не находит MR задачи ADAS-55566."""
        self.assertEqual(dep_pin.source_mr(self.ctx, "ADAS-5556", "adas/software/rc"), "")
        self.assertEqual(dep_pin.source_mr(self.ctx, "ADAS-55566", "adas/software/rc"), "adas/software/rc!1")

    def test_fresh_package_waits_for_new_build(self):
        """п.5: пакет запушен в этом же прогоне — найденная сборка старая, ждём новую."""
        _, waiting = dep_pin.repin(self.ctx, "ADAS-55566", self.wt, fresh={"adas/software/rc"})
        self.assertEqual([u.name for u, _ in waiting], ["rc"])

    def test_auto_step_attempts_per_ticket(self):
        """п.54: шаг пересоздаётся с новым текстом — попытки считаются на задачу; «остановлено владельцем» — стоп."""
        from orchestrator.core import autonomy

        led = self.ctx.ledger
        wid = led.work_enqueue("task.resume", "ADAS-55566@step:aaaa:0", "{}")
        led.work_finish(wid, "failed", "остановлено владельцем: делаю руками")
        open_items.add(
            self.ctx, "ADAS-55566", "step", "new-text", "сделай фикс", owner=open_items.DAEMON, task="сделай фикс"
        )
        with mock.patch.object(autonomy, "does", return_value=True):
            self.assertEqual(open_items.react.run_daemon(self.ctx, "ADAS-55566"), 0)
        self.assertEqual([w["key"] for w in led.work_items("queued")], [])
        p = next(p for p in open_items.items(led, "ADAS-55566") if p["kind"] == "step")
        self.assertEqual(p["owner"], open_items.ME)


class MrBuildPinTest(unittest.TestCase):
    """07.12 adcu!3047: пин на сборку tsr!82 до правки в tsr — правка adcu под новый tsr собиралась против старого."""

    OLD = '        self.requires("tsr/2.4.0-5-g80955d8@atom/mr-82")\n'

    def setUp(self):
        self.wt = tempfile.mkdtemp(prefix="dep_mr_")
        os.makedirs(os.path.join(self.wt, "conan"))
        with open(os.path.join(self.wt, "conan", "conanfile.py"), "w") as f:
            f.write(self.OLD)
        self.tsr = {
            "id": "g/tsr!82",
            "project": "g/tsr",
            "title": "ADAS-52487: LocalMap",
            "branch": "orc/ADAS-52487",
            "sha": "3dd524669cb57de1946b3f9f16ecbb843a1c1a50",
            "published": [{"ref": "tsr/2.4.0-6-g3dd5246@atom/mr-82"}],
        }
        self.ctx = Context(
            settings=Settings({}),
            services=SimpleNamespace(gitlab=FakeGitlab([self.tsr]), jira=None),
            ledger=Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3")),
            log=Logger(quiet=True),
            dry_run=False,
        )
        p = mock.patch.object(dep_pin, "packages", return_value=PKGS)
        p.start()
        self.addCleanup(p.stop)
        self.mr = {"id": "g/adcu!3047", "title": "ADAS-52487: adcu", "branch": "orc/ADAS-52487"}

    def _conanfile(self):
        return open(os.path.join(self.wt, "conan", "conanfile.py")).read()

    def test_old_build_repinned_to_head_build(self):
        notes = dep_pin.sync(self.ctx, self.mr, self.wt)
        self.assertIn('"tsr/2.4.0-6-g3dd5246@atom/mr-82"', self._conanfile())
        self.assertIn("g/tsr!82", notes[0])
        dep_pin.sync(self.ctx, self.mr, self.wt)  # уже на сборке head — ждать нечего

    def test_head_not_built_yet_waits(self):
        self.ctx.services.gitlab.mrs[0]["published"] = [{"ref": "tsr/2.4.0-5-g80955d8@atom/mr-82"}]  # head ещё идёт
        with self.assertRaises(Later):
            dep_pin.sync(self.ctx, self.mr, self.wt)
        with self.assertRaises(Later):
            dep_pin.sync(self.ctx, self.mr, self.wt)
        self.assertEqual(self._conanfile(), self.OLD)

    def test_semver_build_of_old_head_waits(self):
        """08.12 replay!77: appware/2.8.0-dev.69+g963f6c95@atom/mr-399 (semver «+g») не узнавался — правка под
        новый API appware собралась против старой сборки и ушла человеку."""
        with open(os.path.join(self.wt, "conan", "conanfile.py"), "w") as f:
            f.write('        self.requires("appware/2.8.0-dev.69+g963f6c95@atom/mr-399")\n')
        aw = {
            "id": "adas/software/appware!399",
            "project": "adas/software/appware",
            "title": "ADAS-52487: CreateNode",
            "branch": "orc/ADAS-52487",
            "sha": "d866eb1ad0f1aaaa",
            "published": [{"ref": "appware/2.8.0-dev.69+g963f6c95@atom/mr-399"}],
        }
        self.ctx.services.gitlab.mrs.append(aw)
        with self.assertRaises(Later):
            dep_pin.sync(self.ctx, self.mr, self.wt)
        aw["published"] = [{"ref": "appware/2.8.0-dev.70+gd866eb1a@atom/mr-399"}]
        dep_pin.sync(self.ctx, self.mr, self.wt)  # сборка head есть — не ждём

    def test_other_ticket_untouched(self):
        mr = {**self.mr, "title": "ADAS-1: другое", "branch": "orc/ADAS-1"}
        self.assertEqual(dep_pin.sync(self.ctx, mr, self.wt), [])
        self.assertEqual(self._conanfile(), self.OLD)


class BuildShaTest(unittest.TestCase):
    def test_build_sha_both_formats(self):
        from orchestrator.core.services.conan.bump import build_sha, from_head

        self.assertEqual(build_sha("2.4.0-8-g2d2fe03"), "2d2fe03")
        self.assertEqual(build_sha("2.8.0-dev.69+g963f6c95@atom/mr-399"), "963f6c95")
        self.assertEqual(build_sha("2.4.0"), "")
        self.assertTrue(from_head("2.8.0-dev.70+gd866eb1a", "d866eb1ad0f1"))
        self.assertFalse(from_head("2.8.0-dev.69+g963f6c95", "d866eb1ad0f1"))


class WorkDeferTest(unittest.TestCase):
    """Задание ждёт сборку — откладывается без счёта попытки и не берётся до срока; ждёт дольше work_wait_h — сбой."""

    def test_defer_then_claim_after_due(self):
        from orchestrator.agents.work import queue

        now = [1000.0]
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"), clock=lambda: now[0])
        ctx = Context(Settings({}), SimpleNamespace(), led, Logger(quiet=True), dry_run=False, run_id="r")
        ctx.report = lambda *a, **k: None
        led.work_enqueue("t.wait", "k", "{}")
        row = led.work_claim()[0]

        def later(ctx, p):
            raise Later("ждём сборку tsr", seconds=600)

        with mock.patch.dict(queue.HANDLERS, {"t.wait": later}):
            out = queue.run_one(ctx, row)
        self.assertIn("later", out)
        self.assertEqual(led.work_claim(), [])  # срок не подошёл
        now[0] += 601
        again = led.work_claim()
        self.assertEqual((again[0]["id"], again[0]["attempts"]), (row["id"], 1))  # попытка не сгорела


if __name__ == "__main__":
    unittest.main()
