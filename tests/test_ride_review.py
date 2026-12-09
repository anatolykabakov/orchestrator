"""Разбор бегов наката по задачам (agents/ride/ride_review): правки — в MR, правок нет — последний гейт."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.tests._stubs import services
from orchestrator.agents import open_items
from orchestrator.agents.ride import ride_review as RR
from orchestrator.agents.task import review as task_review
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import units

BAG = "BAG_2026_11_19_09_00_00"
MR = {"id": "g/adcu!2918", "project": "g/adcu", "title": "RC на AW", "branch": "orc/ADAS-1", "target": "master"}


class TestRideReview(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.reports = []
        units.put(self.led, "ADAS-1", "ride", {"mr": MR, "desc": "RC на AW", "done": ["2026.47.4"]})
        units.put(self.led, "ADAS-2", "ride", {"mr": {**MR, "id": "g/adcu!1"}, "done": ["2026.47.3"]})
        # ехала в 2026.47.4, но MR в накат не влили — в сборке бега её нет
        units.put(
            self.led,
            "ADAS-3",
            "ride",
            {"mr": {**MR, "id": "g/adcu!3"}, "done": ["2026.47.4"], "ride_mrs": {"2026.47.4": "g/adcu!2931"}},
        )
        self.state = {"2930": "merged", "2931": "opened"}
        self.files, self.open = {}, []
        units.put(
            self.led,
            "ADAS-1",
            "ride",
            {**units.get(self.led, "ADAS-1", "ride"), "ride_mrs": {"2026.47.4": "g/adcu!2930"}},
        )

    def ctx(self):
        c = Context(
            Settings({}),
            services(
                gitlab=SimpleNamespace(
                    live=True,
                    mr_state=lambda proj, iid: {"state": self.state.get(str(iid), "opened")},
                    raw_file=lambda project, path, ref: self.files.get(path, ""),
                    open_mrs=lambda projects: self.open,
                    _enc=lambda p: p,
                    cli=SimpleNamespace(json=lambda m, path: {"id": "aaa"} if "aaa" in path else {}),
                ),
            ),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        c.report = lambda target, text, once="": self.reports.append(text)
        return c

    def queued(self):
        return [(w["kind"], w["key"]) for w in self.led.work_items("queued")]

    def test_bag_queues_only_tasks_of_its_ride(self):
        with mock.patch.object(RR, "ride_versions", return_value=["2026.47.4"]):
            self.assertEqual(RR.queue_reviews(self.ctx(), BAG), ["ADAS-1"])
            self.assertEqual(self.queued(), [(RR.KIND, f"ADAS-1@{BAG}")])

    def test_catalog_commit_decides_the_ride(self):
        rows = [
            {"bag_name": BAG, "adas_root_commit": "abc"},
            {"bag_name": "BAG_2026_11_19_10_00_00", "adas_root_commit": "abc"},
            {"bag_name": "BAG_2026_11_19_11_00_00", "adas_root_commit": "def"},
        ]
        seen = []

        def versions(ctx, bag, sha=""):
            seen.append(sha)
            return ["2026.47.4"] if sha == "abc" else []

        with (
            mock.patch("orchestrator.core.services.bags.catalog", return_value=rows),
            mock.patch.object(RR, "ride_versions", side_effect=versions),
        ):
            items = RR.select(self.ctx(), None)
            self.assertEqual(seen, ["abc", "def"])  # один запрос на коммит, не на бег
            for it in items:
                RR.one(self.ctx(), it)
        self.assertEqual(self.queued(), [(RR.KIND, f"ADAS-1@{BAG}"), (RR.KIND, "ADAS-1@BAG_2026_11_19_10_00_00")])

    def test_only_ride_build_commits_count(self):
        refs = {
            "ride": [{"name": "test/2026.47.4"}, {"name": "test/radar-ego-freshness"}],
            "master": [{"name": "master"}, {"name": "test/2026.47.3"}, {"name": "test/2026.47.4"}],
        }
        ctx = self.ctx()
        for sha, want in (("ride", ["2026.47.4"]), ("master", [])):
            ctx.services.gitlab.cli = SimpleNamespace(json=lambda m, path, sha=sha: refs[sha])
            self.assertEqual(RR.ride_versions(ctx, BAG, sha), want)

    def test_my_mrs_pinned_by_someone_else_rode_too(self):
        # 18.11: LMB !182 и adas-spec !159 запинил в test/2026.47.3 Иван, демон MR в накат не открывал
        self.files = {
            "conan/conanfile.py": 'self.requires("local_map_builder/0.4.14-9-gad29804@atom/mr-182")\n',
            "conan/conan.lock": '"adas-spec/1.26.5-5-g5853c01@atom/mr-159#abc%1",',
        }
        lmb = {"id": "g/local_map_builder!182", "title": "ADAS-52713: LMB", "mine": True, "sha": "x"}
        spec = {"id": "g/adas-spec!159", "title": "ADAS-52713: spec", "mine": True, "sha": "y"}
        other = {"id": "g/navigation!999", "title": "ADAS-9: nav", "mine": True, "sha": "z"}
        adcu = {"id": "adas/mw/adcu/adcu_soc_sw!5", "title": "ADAS-7: adcu", "mine": True, "sha": "aaa"}
        self.open = [lmb, spec, other, adcu]
        with mock.patch("orchestrator.agents.ride.ride_bot.ride_project", return_value="adas/mw/adcu/adcu_soc_sw"):
            got = RR.riders(self.ctx(), "2026.47.3")
        self.assertEqual(sorted(got), ["ADAS-52713", "ADAS-7"])
        self.assertEqual([m["id"] for m in got["ADAS-52713"]["mrs"]], [lmb["id"], spec["id"]])

    def test_ride_bags_announced_once_in_aw_thread(self):
        from orchestrator.agents.ride import aw_ride

        said = []
        aw_ride._save(self.ctx(), "2026.47.4", {"post_id": "root1", "phase": "adcu", "links": {}})
        res = [
            {"bag": "BAG_2", "versions": ["2026.47.4"], "vehicle": "pt-1038", "duration": 900},
            {"bag": "BAG_1", "versions": ["2026.47.4"], "vehicle": "pt-1038", "duration": 300},
            {"bag": "BAG_9", "versions": ["2026.47.9"], "vehicle": "x", "duration": 60},  # нет треда AW
            {"bag": "BAG_0", "versions": [], "vehicle": "x", "duration": 60},  # не накат
        ]
        with mock.patch.object(aw_ride, "_say", side_effect=lambda ctx, text, root="": said.append((root, text))):
            self.assertEqual(RR.announce(self.ctx(), res), {"announced": 2})
            self.assertEqual(RR.announce(self.ctx(), res), {"announced": 0})  # уже объявлены
        self.assertEqual(
            said, [("root1", "Беги наката 2026.47.4:\n- BAG_1 (pt-1038, 5 мин)\n- BAG_2 (pt-1038, 15 мин)")]
        )

    def test_bag_not_uploaded_is_retried(self):
        self.assertEqual(RR.one(self.ctx(), {"bag": BAG, "versions": None}), {"bag": BAG, "queued": None})
        self.assertFalse(self.led.done("ride_review_bag", BAG))
        RR.one(self.ctx(), {"bag": BAG, "versions": []})
        self.assertTrue(self.led.done("ride_review_bag", BAG))

    def _run(self, answer):
        with (
            mock.patch("orchestrator.core.services.bags.smoke.smoke", return_value="паспорт"),
            mock.patch("orchestrator.core.services.bags.read.env_root", return_value="/r"),
            mock.patch.object(RR.land, "turn", return_value=(answer, "s")),
        ):
            return RR.run(self.ctx(), {"unit": "ADAS-1", "bag": BAG, "version": "2026.47.4"})

    def test_findings_go_to_the_mr(self):
        r = self._run(
            {"verdict": "fix", "summary": "s", "findings": [{"mr": "g/adcu!2918", "what": "w", "evidence": "e"}]}
        )
        self.assertEqual(r["findings"], 1)
        work = [w for w in self.led.work_items("queued") if w["kind"] == task_review.WORK_KIND]
        self.assertEqual(len(work), 1)
        payload = json.loads(work[0]["payload"])
        self.assertEqual(payload["mr"]["id"], "g/adcu!2918")
        self.assertIn(BAG, payload["tasks"][0][1]["task"])

    def test_clean_ride_is_the_last_gate(self):
        self._run({"verdict": "clean", "summary": "ок"})
        merge = [p for p in open_items.items(self.led, "ADAS-1") if p["kind"] == "merge"]
        self.assertEqual([p["ref"] for p in merge], ["g/adcu!2918"])
        self.assertTrue(any("последний гейт" in t for t in self.reports))
        self.assertEqual(units.get(self.led, "ADAS-1", "ride_review")[BAG]["verdict"], "clean")

    def test_unclear_goes_to_me(self):
        self._run({"verdict": "unclear", "summary": "нода не работала"})
        self.assertTrue(any("❗ к тебе" in t for t in self.reports))

    def test_off_by_config_is_said_once_and_next_bag_skips_the_model(self):
        # 21.11 ADAS-54976: «rc»=false в node_run_config всех профилей — разбор ушёл «без вывода»
        self._run({"verdict": "off", "key": "rc", "summary": "rc=false, ноды нет в NodeHealth"})
        self.assertTrue(any("⏸" in t and "«rc» выключен" in t and "node_run_config.json" in t for t in self.reports))
        self.assertTrue(any(p["ref"] == "ride_off:ADAS-1:rc" for p in open_items.items(self.led, "ADAS-1")))
        with (
            mock.patch.object(RR, "_rnc", return_value={"rc": False, "da": True}),
            mock.patch.object(RR.land, "turn") as turn,
        ):
            r = RR.run(self.ctx(), {"unit": "ADAS-1", "bag": "BAG_2026_11_21_08_00_00", "version": "2026.47.5"})
        self.assertEqual(r["skipped"], "rc")
        turn.assert_not_called()
        with mock.patch.object(RR, "_rnc", return_value={"rc": True}):  # включили — снова разбираем
            self.assertEqual(RR._still_off(self.ctx(), "ADAS-1", "BAG_X"), "")

    def test_clean_on_old_head_is_not_the_last_gate(self):
        # 21.11 LMB!182: заезд на 85ad024 — «можно вливать», а в MR уже новые коммиты
        commits = [
            {"id": "e93730b0aa", "short_id": "e93730b0", "title": "Merge master"},
            {"id": "deafa317bb", "short_id": "deafa317", "title": "SteadyNow, appware 2.7.0"},
            {"id": "85ad0240cc", "short_id": "85ad0240", "title": "fix"},
        ]
        ctx = self.ctx()
        ctx.services.gitlab.cli = SimpleNamespace(json=lambda m, path, body=None: commits)
        passport = "local_map_builder 0.4.14-8-g85ad0240@atom/mr-2918"
        with (
            mock.patch("orchestrator.core.services.bags.smoke.smoke", return_value=passport),
            mock.patch("orchestrator.core.services.bags.read.env_root", return_value="/r"),
            mock.patch.object(RR.land, "turn", return_value=({"verdict": "clean", "summary": "ок"}, "s")),
        ):
            r = RR.run(ctx, {"unit": "ADAS-1", "bag": BAG, "version": "2026.47.4"})
        self.assertEqual(r["stale"], ["g/adcu!2918"])
        self.assertFalse([p for p in open_items.items(self.led, "ADAS-1") if p["kind"] == "merge"])
        self.assertTrue(any("не на текущем head" in t and "2 коммит" in t for t in self.reports))

    def test_result_goes_to_jira_once_per_bag(self):
        notes = []
        ctx = self.ctx()
        ctx.services.jira = SimpleNamespace(add_comment=lambda key, text, role="": notes.append((key, text)))
        with (
            mock.patch("orchestrator.core.services.bags.smoke.smoke", return_value="паспорт"),
            mock.patch("orchestrator.core.services.bags.read.env_root", return_value="/r"),
            mock.patch.object(
                RR.land, "turn", return_value=({"verdict": "unclear", "summary": "нода не работала"}, "s")
            ),
        ):
            RR.run(ctx, {"unit": "ADAS-1", "bag": BAG, "version": "2026.47.4"})
            RR.run(ctx, {"unit": "ADAS-1", "bag": BAG, "version": "2026.47.4"})
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0][0], "ADAS-1")
        self.assertIn(f"Разбор заезда {BAG} (накат 2026.47.4): без вывода", notes[0][1])

    def test_unparsed_answer_retries(self):
        with self.assertRaises(RuntimeError):
            self._run("не json")


class TestRideVersions(unittest.TestCase):
    def test_firmware_commit_missing_in_repo_is_unknown_not_crash(self):
        """28.11: коммит прошивки бега не из adcu_soc_sw → 404 ронял весь select ride-review."""

        def boom(*a, **k):
            raise RuntimeError("HTTP Error 404: Not Found")

        gl = SimpleNamespace(live=True, cli=SimpleNamespace(json=boom))
        ctx = SimpleNamespace(services=services(gitlab=gl), log=Logger(quiet=True))
        self.assertIsNone(RR.ride_versions(ctx, "BAG_2026_11_27_08_45_42", "6862326d640e"))
        gl.cli.json = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("HTTP Error 502"))
        with self.assertRaises(RuntimeError):  # сбой GitLab — не «сборку не определить», прогон повторится
            RR.ride_versions(ctx, "BAG_x", "abc")


if __name__ == "__main__":
    unittest.main()
