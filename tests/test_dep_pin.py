"""care/dep_pin: stable-пин на невыпущенную версию пакета → пин на сборку MR пакета из той же задачи (ADAS-55566:
adcu ставил rc/1.0.0@atom/stable без тега — lock не собрался, хотя rc!1 уже опубликовал rc@atom/mr-1)."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.care import dep_pin, open_items
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab

PKGS = {"rc": "adas/software/rc", "appware": "adas/software/appware", "navigation": "g/navigation"}
CONANFILE = """
        self.requires("rc/1.0.0@atom/stable")
        self.requires("appware/[^2.7.0]@atom/stable")
        self.requires("navigation/0.16.0@atom/stable")
        self.requires("ldw/0.2.0@atom/mr-29")
"""
RC_MR = {
    "id": "adas/software/rc!1", "project": "adas/software/rc", "title": "ADAS-55566: Перенос rc-ноды",
    "branch": "orc/ADAS-55566", "published": [{"ref": "rc/0.0.0-1-g46fe766@atom/mr-1"}],
}


class DepPinTest(unittest.TestCase):
    def setUp(self):
        self.wt = tempfile.mkdtemp(prefix="dep_")
        os.makedirs(os.path.join(self.wt, "conan"))
        with open(os.path.join(self.wt, "conan", "conanfile.py"), "w") as f:
            f.write(CONANFILE)
        self.gl = FakeGitlab([RC_MR])
        self.gl.tag_pubs = {("g/navigation", "v0.16.0"): {"status": "success", "refs": ["navigation/0.16.0@atom/stable"]}}
        self.ctx = Context(
            settings=Settings({}), services=SimpleNamespace(gitlab=self.gl, jira=None),
            ledger=Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3")), log=Logger(quiet=True), dry_run=False,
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
        _, waiting = dep_pin.repin(self.ctx, "ADAS-99999", self.wt)  # MR пакета не по этой задаче
        self.assertEqual([(u.name, mr) for u, mr in waiting], [("rc", "")])

    def test_build_prereq_closes_when_published(self):
        p = {"kind": "build", "ref": "rc@adas/software/rc"}
        self.gl.mrs[0]["published"] = []
        self.assertEqual(open_items.check_one(self.ctx, "ADAS-55566", p), "")
        self.gl.mrs[0]["published"] = [{"ref": "rc/0.0.0-2-gc81bff8@atom/mr-1"}]
        self.assertIn("rc/0.0.0-2-gc81bff8@atom/mr-1", open_items.check_one(self.ctx, "ADAS-55566", p))


if __name__ == "__main__":
    unittest.main()
