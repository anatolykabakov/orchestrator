"""bump_deps: пакет из лога публикации → пин в связанных MR (по каналу MR или тикету)."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents import bump_deps as BD
from orchestrator.agents import fix_pipeline as FP
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab
from orchestrator.services.bump import is_forward, parse_uploads, pins, replace_pin

TRACE = """\x1b[0;m-------- Uploading artifacts --------
ldw/0.2.0-4-g01f9150@atom/mr-29: Uploading recipe 'ldw/0.2.0-4-g01f9150@atom/mr-29#01f9150a6ce8d65e3ceab24eb4519d2e935e2a91' (39.9KB)
ldw/0.2.0-4-g01f9150@atom/mr-29: Uploading package 'ldw/0.2.0-4-g01f9150@atom/mr-29#01f9150a:29856d54#aa2f'
Upload completed in 0s
"""

CONAN = '''        self.requires("ldw/0.2.0@atom/stable")
        self.requires("navigation/0.14.1-20-geebca02@atom/mr-254", force=True)
        self.options["navigation/*"].build_adas_bridge = True
'''


class TestPure(unittest.TestCase):
    def test_parse_uploads(self):
        self.assertEqual(parse_uploads(TRACE), [("ldw/0.2.0-4-g01f9150@atom/mr-29",
                                                 "01f9150a6ce8d65e3ceab24eb4519d2e935e2a91")])
        self.assertEqual(parse_uploads(TRACE.replace("Upload completed", "Upload failed")), [])

    def test_pins_and_replace(self):
        self.assertEqual(pins(CONAN, "navigation"), [("0.14.1-20-geebca02", "atom/mr-254")])
        out = replace_pin(CONAN, "navigation", "0.14.1-20-geebca02", "atom/mr-254", "0.14.1-25-gabc", "atom/mr-254")
        self.assertIn('"navigation/0.14.1-25-gabc@atom/mr-254", force=True', out)
        self.assertIn('self.options["navigation/*"]', out)  # options не трогаем

    def test_forward(self):
        self.assertTrue(is_forward("0.2.0", "0.2.0-4-g01f9150"))
        self.assertTrue(is_forward("0.14.1-20-geebca02", "0.14.1-25-gabc"))
        self.assertFalse(is_forward("0.2.0", "0.1.9-3-gaaa"))
        self.assertFalse(is_forward("0.2.0-4-gaaa", "0.2.0-4-gbbb"))


class FakeGit:
    def __init__(self, root):
        self.root, self.pushed, self.committed = root, False, []

    def prepared_checkout(self, project, branch):
        return SimpleNamespace(path=self.root, remote_sha="old", project=project)

    def commit_all(self, wt, msg):
        self.committed.append(msg)
        return ["conan/conanfile.py"]

    def push_with_lease(self, wt, branch):
        self.pushed = True
        return True

    def _git(self, *a):
        return SimpleNamespace(stdout="", returncode=0)


PRODUCER = {"id": "g/ldw!29", "iid": 29, "project": "g/ldw", "title": "ADAS-52486: LDW", "branch": "fix/ADAS-52486",
            "mine": True, "sha": "01f9150a", "threads": [], "behind": False, "ci": {"status": "success"},
            "published": [{"ref": "ldw/0.2.0-4-g01f9150@atom/mr-29", "rev": "01f9150a", "job_id": 5554940,
                           "job_url": "https://gl/job/5554940"}]}
CONSUMER = {"id": "g/soc!2819", "iid": 2819, "project": "g/soc", "title": "ADAS-52486: LDW в atom_app",
            "branch": "fix/ADAS-52486", "mine": True, "sha": "c0ffee", "threads": [], "behind": False,
            "target": "master", "ci": {"status": "failed", "kind": "code", "failed": ["build"]},
            "web_url": "https://gl/g/soc/-/merge_requests/2819"}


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

    def _ctx(self, dry=False, **st):
        ctx = Context(Settings({"workspace": self.tmp, "state_dir": self.tmp, **st}),
                      SimpleNamespace(gitlab=self.gl, git=self.git),
                      Ledger(os.path.join(self.tmp, "ledger.sqlite3")), Logger(quiet=True), dry_run=dry,
                      run_id="r1")
        ctx.lockdir = self.tmp
        return ctx

    def test_red_mr_gets_bump_by_ticket_instead_of_coder(self):
        ctx = self._ctx()
        with mock.patch.object(FP, "lockdir", return_value=self.tmp), \
             mock.patch.object(BD, "lock_update", return_value=True) as lock, \
             mock.patch.object(FP, "_code_fix") as coder:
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
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])  # одна попытка на (MR, пакет)

    def test_by_ticket_can_be_disabled(self):
        ctx = self._ctx(fix_pipeline={"bump_by_ticket": False})
        self.assertEqual(BD.plan(ctx, self.gl.get_mr("g/soc!2819")), [])

    def test_pin_on_producer_channel_bumps_without_ticket(self):
        nav = {**PRODUCER, "id": "g/nav!254", "iid": 254, "project": "g/nav", "title": "feature/aw",
               "branch": "feature/aw", "published": [{"ref": "navigation/0.14.1-25-gabc@atom/mr-254"}]}
        self.gl.mrs[0] = nav
        b = BD.plan(self._ctx(), self.gl.get_mr("g/soc!2819"))
        self.assertEqual([(x["name"], x["new_ver"], x["why"]) for x in b],
                         [("navigation", "0.14.1-25-gabc", "пин на этот MR")])

    def test_lockfile_without_script_not_pushed(self):
        open(os.path.join(self.tmp, "conan", "conan.lock"), "w").write("{}")
        ctx = self._ctx()
        with mock.patch.object(BD, "lock_update", return_value=None):
            with self.assertRaises(FP.SkipItem):
                BD.apply(ctx, self.gl.get_mr("g/soc!2819"), BD.plan(ctx, self.gl.get_mr("g/soc!2819")))
        self.assertFalse(self.git.pushed)
        self.assertTrue(any("нет скрипта lock" in r for r in ctx.reports))

    def test_lock_failure_goes_to_human(self):
        ctx = self._ctx()
        with mock.patch.object(BD, "lock_update", return_value=False):
            with self.assertRaises(FP.SkipItem):
                BD.apply(ctx, self.gl.get_mr("g/soc!2819"), BD.plan(ctx, self.gl.get_mr("g/soc!2819")))
        self.assertFalse(self.git.pushed)
        self.assertTrue(any("lockfile не перегенерировался" in r for r in ctx.reports))


if __name__ == "__main__":
    unittest.main()
