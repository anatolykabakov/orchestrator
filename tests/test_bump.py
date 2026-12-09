"""bump_deps: пакет из лога публикации → пин в связанных MR (по каналу MR или тикету)."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.ci import bump_deps as BD
from orchestrator.agents.ci import bump as FP_bump, ci as FP_ci, one as FP
from orchestrator.core.services.vcs import build_gate as BG
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import FakeGitlab
from orchestrator.core.services.conan.bump import is_forward, parse_uploads, pins, replace_pin

TRACE = """\x1b[0;m-------- Uploading artifacts --------
ldw/0.2.0-4-g01f9150@atom/mr-29: Uploading recipe 'ldw/0.2.0-4-g01f9150@atom/mr-29#01f9150a6ce8d65e3ceab24eb4519d2e935e2a91' (39.9KB)
ldw/0.2.0-4-g01f9150@atom/mr-29: Uploading package 'ldw/0.2.0-4-g01f9150@atom/mr-29#01f9150a:29856d54#aa2f'
Upload completed in 0s
"""

CONAN = """        self.requires("ldw/0.2.0@atom/stable")
        self.requires("navigation/0.14.1-20-geebca02@atom/mr-254", force=True)
        self.options["navigation/*"].build_adas_bridge = True
"""


class TestPure(unittest.TestCase):
    def test_parse_uploads(self):
        self.assertEqual(
            parse_uploads(TRACE), [("ldw/0.2.0-4-g01f9150@atom/mr-29", "01f9150a6ce8d65e3ceab24eb4519d2e935e2a91")]
        )
        self.assertEqual(parse_uploads(TRACE.replace("Upload completed", "Upload failed")), [])

    def test_parse_uploads_already_in_server(self):
        # 09.12 lmb 0.16.0: рецепт уже на сервере — пакет есть, хоть джоба его и не выгружала заново
        trace = (
            "jsoncpp/1.9.6: Recipe 'jsoncpp/1.9.6#c3730c79' already in server, skipping upload\n"
            "local_map_builder/0.16.0@atom/stable: Recipe 'local_map_builder/0.16.0@atom/stable#75157063' "
            "already in server, skipping upload\n"
            "local_map_builder/0.16.0@atom/stable: Package 'local_map_builder/0.16.0@atom/stable#75157063:48a5#6f7c' "
            "already in server, skipping upload\n"
            "Upload completed in 0s\n"
        )
        self.assertEqual(
            parse_uploads(trace),
            [("jsoncpp/1.9.6", "c3730c79"), ("local_map_builder/0.16.0@atom/stable", "75157063")],
        )

    def test_pins_and_replace(self):
        self.assertEqual(pins(CONAN, "navigation"), [("0.14.1-20-geebca02", "atom/mr-254")])
        out = replace_pin(CONAN, "navigation", "0.14.1-20-geebca02", "atom/mr-254", "0.14.1-25-gabc", "atom/mr-254")
        self.assertIn('"navigation/0.14.1-25-gabc@atom/mr-254", force=True', out)
        self.assertIn('self.options["navigation/*"]', out)  # options не трогаем

    def test_pin_with_recipe_revision(self):
        """sfs в adcu!2830: пин с ревизией рецепта — распознаётся; при бампе ревизия снимается."""
        t = 'self.requires("sensors_functions_status/0.0.12@atom/mr-19#ec5366a906180041273a6b68fef666fc72bb21b0")'
        self.assertEqual(pins(t, "sensors_functions_status"), [("0.0.12", "atom/mr-19")])
        out = replace_pin(t, "sensors_functions_status", "0.0.12", "atom/mr-19", "0.0.13", "atom/stable")
        self.assertEqual(out, 'self.requires("sensors_functions_status/0.0.13@atom/stable")')

    def test_forward(self):
        self.assertTrue(is_forward("0.2.0", "0.2.0-4-g01f9150"))
        self.assertTrue(is_forward("0.14.1-20-geebca02", "0.14.1-25-gabc"))
        self.assertFalse(is_forward("0.2.0", "0.1.9-3-gaaa"))
        self.assertFalse(is_forward("0.2.0-4-gaaa", "0.2.0-4-gbbb"))

    def test_forward_semver_prerelease_with_build_metadata(self):
        # appware: сборки MR — 2.8.0-dev.N+g<sha> (adcu!2935 стоял на dev.35, dev.36 считался «не вперёд»)
        self.assertTrue(is_forward("2.8.0-dev.35+gd92df07d", "2.8.0-dev.36+g75b41627"))
        self.assertFalse(is_forward("2.8.0-dev.36+g75b41627", "2.8.0-dev.35+gd92df07d"))
        self.assertTrue(is_forward("2.7.0", "2.8.0-dev.35+gd92df07d"))  # новая минорная, пусть и dev
        self.assertTrue(is_forward("2.8.0-dev.36+g75b41627", "2.8.0"))  # релиз позже своих dev
        self.assertFalse(is_forward("2.8.0", "2.8.0-dev.40+gabc1234"))
        self.assertTrue(is_forward("2.7.0-rc.2", "2.7.0-rc.3"))


class FakeGit:
    def __init__(self, root):
        self.root, self.pushed, self.committed, self.calls = root, False, [], []

    def prepared_checkout(self, project, branch):
        return SimpleNamespace(path=self.root, remote_sha="old", project=project)

    def commit_all(self, wt, msg):
        self.committed.append(msg)
        return ["conan/conanfile.py"]

    def push_with_lease(self, wt, branch):
        self.pushed = True
        return True

    def _git(self, *a):
        self.calls.append(a[1:])
        return SimpleNamespace(stdout="", returncode=0)


PRODUCER = {
    "id": "g/ldw!29",
    "iid": 29,
    "project": "g/ldw",
    "title": "ADAS-52486: LDW",
    "branch": "fix/ADAS-52486",
    "mine": True,
    "sha": "01f9150a",
    "threads": [],
    "behind": False,
    "ci": {"status": "success"},
    "published": [
        {
            "ref": "ldw/0.2.0-4-g01f9150@atom/mr-29",
            "rev": "01f9150a",
            "job_id": 5554940,
            "job_url": "https://gl/job/5554940",
        }
    ],
}
CONSUMER = {
    "id": "g/soc!2819",
    "iid": 2819,
    "project": "g/soc",
    "title": "ADAS-52486: LDW в atom_app",
    "branch": "fix/ADAS-52486",
    "mine": True,
    "sha": "c0ffee",
    "threads": [],
    "behind": False,
    "target": "master",
    "ci": {"status": "failed", "kind": "code", "failed": ["build"]},
    "web_url": "https://gl/g/soc/-/merge_requests/2819",
}


class TestFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bump_")
        os.makedirs(os.path.join(self.tmp, "traces"))
        os.makedirs(os.path.join(self.tmp, "conan"))
        with open(os.path.join(self.tmp, "conan", "conanfile.py"), "w") as f:
            f.write(CONAN)
        self.gl = FakeGitlab([dict(PRODUCER), dict(CONSUMER)])
        self.gl.files = {("g/soc", "conan/conanfile.py", "fix/ADAS-52486"): CONAN}
        self.git = FakeGit(self.tmp)
        BD._RUN_CACHE.clear()
        BD._PLAN_CACHE.clear()

    def _ctx(self, dry=False, **st):
        ctx = Context(
            Settings({"workspace": self.tmp, "state_dir": self.tmp, **st}),
            SimpleNamespace(gitlab=self.gl, git=self.git),
            Ledger(os.path.join(self.tmp, "ledger.sqlite3")),
            Logger(quiet=True),
            dry_run=dry,
            run_id="r1",
        )
        ctx.lockdir = self.tmp
        return ctx

    def test_red_mr_gets_bump_by_ticket_instead_of_coder(self):
        ctx = self._ctx()
        with (
            mock.patch.object(FP_bump, "lockdir", return_value=self.tmp),
            mock.patch.object(BG, "lock_update", return_value=True) as lock,
            mock.patch.object(FP_ci, "code_fix") as coder,
        ):
            out = FP.fix_pipeline_one(ctx, self.gl.get_mr("g/soc!2819"))
        self.assertEqual(out["actions"], ["bump"])
        coder.assert_not_called()
        lock.assert_called_once()
        self.assertTrue(self.git.pushed)
        self.assertIn("Bump ldw to 0.2.0-4-g01f9150@atom/mr-29 (ldw из ldw!29)", self.git.committed[0])
        with open(os.path.join(self.tmp, "conan", "conanfile.py")) as f:
            self.assertIn('"ldw/0.2.0-4-g01f9150@atom/mr-29"', f.read())
        self.assertIn("тикет ADAS-52486", ctx.reports[0])
        BD._RUN_CACHE.clear()
        BD._PLAN_CACHE.clear()
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])  # одна попытка на (MR, пакет)

    def test_by_ticket_can_be_disabled(self):
        ctx = self._ctx(fix_pipeline={"bump_by_ticket": False})
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])

    def test_pin_on_producer_channel_bumps_without_ticket(self):
        nav = {
            **PRODUCER,
            "id": "g/nav!254",
            "iid": 254,
            "project": "g/nav",
            "title": "feature/aw",
            "branch": "feature/aw",
            "published": [{"ref": "navigation/0.14.1-25-gabc@atom/mr-254"}],
        }
        self.gl.mrs[0] = nav
        b = BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819"))
        self.assertEqual(
            [(x["name"], x["new_ver"], x["why"]) for x in b], [("navigation", "0.14.1-25-gabc", "пин на этот MR")]
        )

    def test_shared_temp_channel_does_not_link(self):
        """adcu!2830: пин navigation@atom/temp — канал общий для всех MR navigation; мой MR с публикацией
        в temp — не источник этого пина (было «пин на этот MR» и бамп чужой по смыслу сборкой)."""
        temp = CONAN.replace("navigation/0.14.1-20-geebca02@atom/mr-254", "navigation/0.14.1-7-g6541c8f@atom/temp")
        self.gl.files = {("g/soc", "conan/conanfile.py", "fix/ADAS-52486"): temp}
        nav = {
            **PRODUCER,
            "id": "g/nav!413",
            "iid": 413,
            "project": "g/nav",
            "title": "ADAS-1: x",
            "branch": "orc/ADAS-1",
            "published": [{"ref": "navigation/0.14.1-11-g2fd5ed0@atom/temp"}],
        }
        self.gl.mrs[0] = nav
        b = BD.plan(self._ctx(fix_pipeline={"bump_by_ticket": False}), self.gl.get_mr("g/soc!2819"))
        self.assertEqual([x["name"] for x in b], [])

    def test_lockfile_without_script_not_pushed(self):
        open(os.path.join(self.tmp, "conan", "conan.lock"), "w").write("{}")
        ctx = self._ctx()
        with mock.patch.object(BG, "lock_update", return_value=None):
            with self.assertRaises(FP.SkipItem):
                BD.apply(ctx, self.gl.get_mr("g/soc!2819"), BD.plan(ctx, self.gl.get_mr("g/soc!2819")))
        self.assertFalse(self.git.pushed)
        self.assertTrue(any("нет скрипта lock" in r for r in ctx.reports))

    def test_lock_failure_goes_to_human(self):
        ctx = self._ctx()
        with mock.patch.object(BG, "lock_update", return_value=False):
            with self.assertRaises(FP.SkipItem):
                BD.apply(ctx, self.gl.get_mr("g/soc!2819"), BD.plan(ctx, self.gl.get_mr("g/soc!2819")))
        self.assertFalse(self.git.pushed)
        self.assertTrue(any("lockfile не перегенерировался" in r for r in ctx.reports))


class TestBumpAgainstBranch(unittest.TestCase):
    """08.12 adcu!3047: бамп решён по старой голове, а правка задачи уже поставила тот же пин — коммит «Bump» из одного
    lock уронил conan-lock-check; lock adcu пишет CI — свой в коммит не кладём."""

    setUp, _ctx = TestFlow.setUp, TestFlow._ctx

    def test_pin_already_in_branch_is_not_bumped(self):
        ctx = self._ctx()
        bumps = BD.plan(ctx, self.gl.get_mr("g/soc!2819"))
        path = os.path.join(self.tmp, "conan", "conanfile.py")
        with open(path, "w") as f:
            f.write(CONAN.replace("ldw/0.2.0@atom/stable", "ldw/0.2.0-4-g01f9150@atom/mr-29"))
        with mock.patch.object(BG, "lock_update", return_value=True) as lock:
            out = BD.apply(ctx, self.gl.get_mr("g/soc!2819"), bumps)
        self.assertIn("уже в ветке", out)
        lock.assert_not_called()
        self.assertEqual((self.git.committed, self.git.pushed), ([], False))

    def test_lock_by_ci_project_commits_conanfile_only(self):
        open(os.path.join(self.tmp, "conan", "conan.lock"), "w").write("{}")
        ctx = self._ctx(lock_ci_update=["g/soc"])
        with (
            mock.patch.object(BG, "lock_update", return_value=True),
            mock.patch.object(BG, "_restore_locks") as restore,
        ):
            BD.apply(ctx, self.gl.get_mr("g/soc!2819"), BD.plan(ctx, self.gl.get_mr("g/soc!2819")))
        restore.assert_called()  # lock — как в ветке: в MR его пишет CI (local_lock)
        self.assertTrue(self.git.pushed)


STABLE_CONAN = """        self.requires("ldw/0.2.0-4-g01f9150@atom/mr-29")
"""


class TestStable(unittest.TestCase):
    """Пин на сборку MR, MR влит → стабильный пакет тега (тег и его пайплайн — человек)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="stab_")
        os.makedirs(os.path.join(self.tmp, "traces"))
        mr = {**CONSUMER, "ci": {"status": "success"}}
        self.gl = FakeGitlab([mr])
        self.gl.files = {("g/soc", "conan/conanfile.py", "fix/ADAS-52486"): STABLE_CONAN}
        self.gl.states = {"g/ldw!29": {"state": "merged", "merge_sha": "m1"}}
        BD._RUN_CACHE.clear()
        BD._PLAN_CACHE.clear()

    def _ctx(self):
        return Context(
            Settings({"workspace": self.tmp, "fix_pipeline": {"packages": {"ldw": "g/ldw"}}}),
            SimpleNamespace(gitlab=self.gl, git=None),
            Ledger(os.path.join(self.tmp, "ledger.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def test_no_tag_yet_reports_once_and_waits(self):
        ctx = self._ctx()
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.assertEqual(len(ctx.reports), 1)
        self.assertIn("ldw!29 влит, стабильного тега с ним ещё нет", ctx.reports[0])

    def test_tag_published_bumps_to_stable(self):
        self.gl.tags = {("g/ldw", "m1"): ["0.2.2", "0.2.1"]}
        self.gl.tag_pubs = {
            ("g/ldw", "0.2.1"): {"status": "success", "refs": ["ldw/0.2.1@atom/stable"], "job_url": "j"}
        }
        b = BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819"))
        self.assertEqual(
            [(x["new_ver"], x["new_chan"], x["why"]) for x in b], [("0.2.1", "atom/stable", "ldw!29 влит, тег 0.2.1")]
        )  # 0.2.2 не опубликован — 0.2.1

    def test_latest_published_tag_wins(self):
        """После тега с мержем вышел новый — берём последний опубликованный (по имени пакета)."""
        self.gl.tags = {("g/ldw", "m1"): ["0.2.1", "0.2.3", "0.2.2"]}
        self.gl.tag_pubs = {
            (("g/ldw", t)): {"status": "success", "refs": [f"ldw/{t}@atom/stable"], "job_url": "j"}
            for t in ("0.2.1", "0.2.2", "0.2.3")
        }
        b = BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819"))
        self.assertEqual([(x["new_ver"], x["why"]) for x in b], [("0.2.3", "ldw!29 влит, тег 0.2.3")])

    def test_newest_tag_still_publishing_waits(self):
        self.gl.tags = {("g/ldw", "m1"): ["0.2.1", "0.2.2"]}
        self.gl.tag_pubs = {
            ("g/ldw", "0.2.1"): {"status": "success", "refs": ["ldw/0.2.1@atom/stable"], "job_url": "j"},
            ("g/ldw", "0.2.2"): {"status": "running", "refs": [], "job_url": ""},
        }
        self.assertEqual(BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819")), [])  # ждём 0.2.2, не 0.2.1

    def test_unparsed_mr_build_version_still_goes_to_stable(self):
        """parking_node «0.0.0-c49da6ad@atom/mr-396»: версию сборки MR не разобрать, но тег содержит
        влитый MR — переход на stable (было: «не вперёд» — пин стоял)."""
        self.gl.files = {
            (
                "g/soc",
                "conan/conanfile.py",
                "fix/ADAS-52486",
            ): '        self.requires("ldw/0.0.0-c49da6ad@atom/mr-29")\n'
        }
        self.gl.tags = {("g/ldw", "m1"): ["4.1.0"]}
        self.gl.tag_pubs = {
            ("g/ldw", "4.1.0"): {"status": "success", "refs": ["ldw/4.1.0@atom/stable"], "job_url": "j"}
        }
        b = BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819"))
        self.assertEqual(
            [(x["old_ver"], x["new_ver"], x["new_chan"]) for x in b], [("0.0.0-c49da6ad", "4.1.0", "atom/stable")]
        )

    def test_pin_not_changed_by_this_mr_is_left_alone(self):
        """Пин тот же, что в target, — его поставил не этот MR: на релиз не переводим."""
        self.gl.files[("g/soc", "conan/conanfile.py", "master")] = STABLE_CONAN
        self.gl.tags = {("g/ldw", "m1"): ["0.2.1"]}
        self.gl.tag_pubs = {
            ("g/ldw", "0.2.1"): {"status": "success", "refs": ["ldw/0.2.1@atom/stable"], "job_url": "j"}
        }
        self.assertEqual(BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819")), [])

    def test_changed_is_against_merge_base_not_current_target(self):
        """Отставший MR: пин совпадает с точкой ответвления, target ушёл вперёд — это не изменение MR (!2751)."""
        self.gl.bases = {"g/soc!2819": "base1"}
        self.gl.files[("g/soc", "conan/conanfile.py", "base1")] = STABLE_CONAN
        self.gl.files[("g/soc", "conan/conanfile.py", "master")] = '        self.requires("ldw/0.3.0@atom/stable")\n'
        ctx = self._ctx()
        path, text = BD._conanfile(ctx, self.gl.get_mr("g/soc!2819"))
        self.assertEqual(BD._changed(ctx, self.gl.get_mr("g/soc!2819"), path, text), set())

    def test_temp_build_in_tag_goes_to_latest_release(self):
        """navigation@atom/temp из !394: коммит сборки вошёл в тег — переводим на самый новый опубликованный."""
        self.gl.files = {
            (
                "g/soc",
                "conan/conanfile.py",
                "fix/ADAS-52486",
            ): '        self.requires("ldw/0.14.1-18-g4026b9b33@atom/temp")\n'
        }
        self.gl.tags = {("g/ldw", "4026b9b33"): ["0.14.2", "0.14.3"]}
        self.gl.tag_pubs = {
            ("g/ldw", t): {"status": "success", "refs": [f"ldw/{t}@atom/stable"], "job_url": "j"}
            for t in ("0.14.2", "0.14.3")
        }
        b = BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819"))
        self.assertEqual(
            [(x["old_chan"], x["new_ver"], x["new_chan"]) for x in b], [("atom/temp", "0.14.3", "atom/stable")]
        )

    def test_temp_build_of_rewritten_mr_found_via_its_merge(self):
        """navigation!394: ветку переписали перед вливанием — коммита сборки в теге нет; MR сборки влит,
        его merge-коммит в теге v0.15.0 — переводим."""
        self.gl.files = {
            (
                "g/soc",
                "conan/conanfile.py",
                "fix/ADAS-52486",
            ): '        self.requires("ldw/0.14.1-18-g4026b9b33@atom/temp")\n'
        }
        self.gl.commit_mr = {("g/ldw", "4026b9b33"): [{"iid": 394, "state": "merged", "merge_sha": "8a9fc3c9"}]}
        self.gl.tags = {("g/ldw", "8a9fc3c9"): ["v0.15.0"]}
        self.gl.tag_pubs = {
            ("g/ldw", "v0.15.0"): {"status": "success", "refs": ["ldw/0.15.0@atom/stable"], "job_url": "j"}
        }
        b = BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819"))
        self.assertEqual([(x["old_chan"], x["new_ver"]) for x in b], [("atom/temp", "0.15.0")])

    def test_release_in_mr_requires_newer_dependency(self):
        """adcu!2830: navigation 0.15.0 (уже stable в MR) требует adas-spec 1.26.5, в MR 1.26.4 → поднять."""
        conan = (
            '        self.requires("ldw/0.15.0@atom/stable")\n'
            '        self.requires("adas-spec/1.26.4@atom/stable")\n'
        )
        self.gl.files = {
            ("g/soc", "conan/conanfile.py", "fix/ADAS-52486"): conan,
            ("g/ldw", "conan/conanfile.py", "v0.15.0"): '    "adas-spec/1.26.5@atom/stable",\n',
        }
        ctx = Context(
            Settings({"workspace": self.tmp, "fix_pipeline": {"packages": {"ldw": "g/ldw", "adas-spec": "g/spec"}}}),
            SimpleNamespace(gitlab=self.gl, git=None),
            Ledger(os.path.join(self.tmp, "l2.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        b = BD.plan(ctx, self.gl.get_mr("g/soc!2819"))
        self.assertEqual([(x["name"], x["old_ver"], x["new_ver"]) for x in b], [("adas-spec", "1.26.4", "1.26.5")])

    def test_build_not_in_any_tag_stays(self):
        """turning_assistant 3.0.0-5-g4f888ae@atom/dev: в 3.4.0 (другая линия) коммита нет — не трогаем."""
        self.gl.files = {
            (
                "g/soc",
                "conan/conanfile.py",
                "fix/ADAS-52486",
            ): '        self.requires("ldw/3.0.0-5-g4f888ae@atom/dev")\n'
        }
        self.gl.tag_pubs = {
            ("g/ldw", "3.4.0"): {"status": "success", "refs": ["ldw/3.4.0@atom/stable"], "job_url": "j"}
        }
        self.assertEqual(BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819")), [])

    def test_tag_pipeline_running_waits_failed_reports(self):
        self.gl.tags = {("g/ldw", "m1"): ["0.2.1"]}
        self.gl.tag_pubs = {("g/ldw", "0.2.1"): {"status": "running", "refs": [], "job_url": ""}}
        ctx = self._ctx()
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.assertEqual(ctx.reports, [])
        self.gl.tag_pubs[("g/ldw", "0.2.1")] = {"status": "failed", "refs": [], "job_url": "j"}
        BD._PLAN_CACHE.clear()  # следующий цикл демона
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.assertIn("публикация ldw по тегу 0.2.1 упала", ctx.reports[0])

    def test_tag_without_pipeline_asks_to_run_it(self):
        self.gl.tags = {("g/ldw", "m1"): ["0.2.1"]}
        ctx = self._ctx()
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.assertIn("тег 0.2.1 с ldw!29 есть, но пакет ldw не опубликован", ctx.reports[0])

    def test_open_foreign_source_new_build_bumped(self):
        """MR-источник чужой (не в моих open_mrs), открыт, его head опубликовал новую сборку → поднять."""
        self.gl.states = {"g/ldw!29": {"state": "opened", "merge_sha": "", "sha": "abc1234ffff"}}
        self.gl.pubs = {"g/ldw!29": [{"ref": "ldw/0.2.0-7-gabc1234@atom/mr-29", "job_url": "j"}]}
        b = BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819"))
        self.assertEqual(
            [(x["new_ver"], x["new_chan"], x["why"]) for x in b],
            [("0.2.0-7-gabc1234", "atom/mr-29", "новая сборка ldw!29")],
        )

    def test_open_foreign_source_same_build_or_no_publish_waits(self):
        self.gl.states = {"g/ldw!29": {"state": "opened", "merge_sha": "", "sha": "h1"}}
        self.gl.pubs = {"g/ldw!29": [{"ref": "ldw/0.2.0-4-g01f9150@atom/mr-29"}]}  # то, что уже стоит
        ctx = self._ctx()
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.gl.states["g/ldw!29"]["sha"] = "h2"
        self.gl.pubs["g/ldw!29"] = []  # новый head, пайплайн ещё идёт
        BD._PLAN_CACHE.clear()
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.assertEqual(ctx.reports, [])

    def test_open_source_mr_not_touched(self):
        self.gl.states = {"g/ldw!29": {"state": "opened", "merge_sha": ""}}
        self.gl.pubs = {"g/ldw!29": []}
        ctx = self._ctx()
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.assertEqual(ctx.reports, [])


class TestRelease(unittest.TestCase):
    """Пин на релиз-кандидат → финальный релиз, когда пайплайн тега его опубликовал."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rel_")
        self.gl = FakeGitlab([{**CONSUMER, "ci": {"status": "success"}}])
        self.gl.files = {
            (
                "g/soc",
                "conan/conanfile.py",
                "fix/ADAS-52486",
            ): '        self.requires("appware/2.7.0-rc.2@atom/stable")\n'
        }
        BD._RUN_CACHE.clear()
        BD._PLAN_CACHE.clear()

    def _ctx(self):
        return Context(
            Settings({"workspace": self.tmp, "fix_pipeline": {"packages": {"appware": "g/aw"}}}),
            SimpleNamespace(gitlab=self.gl, git=None),
            Ledger(os.path.join(self.tmp, "ledger.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def test_final_tag_published_bumps(self):
        self.gl.tag_pubs = {
            ("g/aw", "v2.7.0"): {"status": "success", "refs": ["appware/2.7.0@atom/stable"], "job_url": "j"}
        }
        b = BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819"))
        self.assertEqual(
            [(x["old_ver"], x["new_ver"], x["new_chan"], x["why"]) for x in b],
            [("2.7.0-rc.2", "2.7.0", "atom/stable", "вышел релиз appware v2.7.0")],
        )

    def test_no_tag_or_running_waits_silently(self):
        ctx = self._ctx()
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.gl.tag_pubs = {("g/aw", "v2.7.0"): {"status": "running", "refs": [], "job_url": ""}}
        BD._PLAN_CACHE.clear()
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])
        self.assertEqual(ctx.reports, [])

    def test_release_pulls_required_dependency(self):
        """adcu !2841: appware 2.7.0 требует adas-spec 1.26.3, в MR 1.25.1 — бампаем вместе."""
        self.gl.files[("g/soc", "conan/conanfile.py", "fix/ADAS-52486")] = (
            '        self.requires("appware/2.7.0-rc.2@atom/stable")\n'
            '        self.requires("adas-spec/1.25.1@atom/stable", override=True)\n'
        )
        self.gl.files[("g/aw", "conan/conanfile.py", "v2.7.0")] = (
            '        self.requires("adas-spec/1.26.3@atom/stable")\n'
        )
        self.gl.tag_pubs = {
            ("g/aw", "v2.7.0"): {"status": "success", "refs": ["appware/2.7.0@atom/stable"], "job_url": "j"}
        }
        ctx = Context(
            Settings({"workspace": self.tmp, "fix_pipeline": {"packages": {"appware": "g/aw", "adas-spec": "g/spec"}}}),
            SimpleNamespace(gitlab=self.gl, git=None),
            Ledger(os.path.join(self.tmp, "l2.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r2",
        )
        b = BD.plan(ctx, self.gl.get_mr("g/soc!2819"))
        self.assertEqual(
            [(x["name"], x["old_ver"], x["new_ver"], x["why"]) for x in b],
            [
                ("appware", "2.7.0-rc.2", "2.7.0", "вышел релиз appware v2.7.0"),
                ("adas-spec", "1.25.1", "1.26.3", "требует appware 2.7.0"),
            ],
        )

    def test_release_does_not_downgrade_dependency(self):
        self.gl.files[("g/soc", "conan/conanfile.py", "fix/ADAS-52486")] = (
            '        self.requires("appware/2.7.0-rc.2@atom/stable")\n'
            '        self.requires("adas-spec/1.27.0@atom/stable", override=True)\n'
        )
        self.gl.files[("g/aw", "conan/conanfile.py", "v2.7.0")] = (
            '        self.requires("adas-spec/1.26.3@atom/stable")\n'
        )
        self.gl.tag_pubs = {
            ("g/aw", "v2.7.0"): {"status": "success", "refs": ["appware/2.7.0@atom/stable"], "job_url": "j"}
        }
        ctx = Context(
            Settings({"workspace": self.tmp, "fix_pipeline": {"packages": {"appware": "g/aw", "adas-spec": "g/spec"}}}),
            SimpleNamespace(gitlab=self.gl, git=None),
            Ledger(os.path.join(self.tmp, "l3.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r3",
        )
        self.assertEqual([x["name"] for x in BD.plan(ctx, self.gl.get_mr("g/soc!2819"))], ["appware"])


class TestDropFromLock(unittest.TestCase):
    def test_old_version_and_overrides_removed(self):
        import json
        from orchestrator.core.services.conan.bump import drop_from_lock

        lock = {
            "version": "0.5",
            "requires": ["adas-spec/1.25.1@atom/stable#c0ca%1", "appware/2.7.0@atom/stable#8e%2"],
            "overrides": {
                "adas-spec/1.26.3@atom/stable": ["adas-spec/1.25.1@atom/stable"],
                "boost/1.87.0": ["boost/1.86.0"],
            },
        }
        out = json.loads(drop_from_lock(json.dumps(lock), "adas-spec", "1.25.1"))
        self.assertEqual(out["requires"], ["appware/2.7.0@atom/stable#8e%2"])
        self.assertEqual(list(out["overrides"]), ["boost/1.87.0"])
        self.assertEqual(drop_from_lock("не json", "adas-spec", "1.25.1"), "не json")


class TestFromHead(unittest.TestCase):
    def test_squash_build_of_current_head(self):
        from orchestrator.agents.ci.bump_deps import from_head
        from orchestrator.core.services.conan.bump import is_forward

        old, new = "0.15.0-22-gacea22ec", "0.15.0-3-g9812325e"
        self.assertFalse(is_forward(old, new))  # по номеру — «назад»
        self.assertTrue(from_head(new, "9812325ebfbd1234"))  # но собрана с текущего head
        self.assertFalse(from_head(old, "9812325ebfbd1234"))  # старая сборка того же канала — нет
        self.assertFalse(from_head("0.15.0", "9812325e"))  # стабильная — без хеша
        self.assertTrue(from_head("2.8.0-dev.36+g75b41627", "75b41627c588451a"))  # semver: +g<hash>


if __name__ == "__main__":
    unittest.main()
