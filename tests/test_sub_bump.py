"""Задача правит сабмодуль adcu (atom_addon) — MR в adcu со сдвигом ссылки (task/sub_bump.sub_bump_mr), на живом git."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.task import sub_bump as land
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings

ADDON = "adas/mw/adcu/ft_project_atom_addon"
PATH = "depend/atom_addon"


def _git(cwd, *a):
    r = subprocess.run(
        ["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", *a], capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


class TestSubBumpMr(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.origin = os.path.join(self.tmp, "origin")
        os.makedirs(self.origin)
        _git(self.origin, "init", "-q", "-b", "master")
        with open(os.path.join(self.origin, "README"), "w") as f:
            f.write("adcu\n")
        _git(self.origin, "add", "-A")
        _git(self.origin, "update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},{PATH}")
        _git(self.origin, "commit", "-qm", "base")
        _git(self.origin, "config", "receive.denyCurrentBranch", "ignore")
        self.base = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.origin, self.base], check=True)
        self.mrs, self.created = [], []
        gl = SimpleNamespace(
            _enc=lambda p: p,
            cli=SimpleNamespace(json=lambda method, path, body=None: list(self.mrs)),
            create_mr=lambda *a: self.created.append(a) or "adas/mw/adcu/adcu_soc_sw!2950",
        )
        led = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        self.ctx = Context(Settings({}), SimpleNamespace(gitlab=gl), led, Logger(quiet=True), dry_run=False, run_id="r")

    def _bump(self, sha):
        with (
            mock.patch("orchestrator.agents.care.ride.ride_pin.sub_paths", return_value={ADDON: PATH}),
            mock.patch.object(land, "ensure_repo", return_value=self.base),
            mock.patch("orchestrator.services.vcs.repo.git_authurl", return_value=self.origin),
        ):
            return land.sub_bump_mr(self.ctx, ADDON, "orc/ADAS-55840", sha, "ADAS-55840", "пулы DA", f"{ADDON}!346")

    def _link(self):
        return _git(self.origin, "ls-tree", "orc/ADAS-55840", "--", PATH).split()[2]

    def test_branch_from_master_then_commit_on_top(self):
        self.assertEqual(self._bump("b" * 40), "adas/mw/adcu/adcu_soc_sw!2950")
        self.assertEqual(self._link(), "b" * 40)
        proj, src, dst, title, body = self.created[0]
        self.assertEqual((proj, src, dst), ("adas/mw/adcu/adcu_soc_sw", "orc/ADAS-55840", "master"))
        self.assertTrue(title.startswith("ADAS-55840: пулы DA"), title)  # ключ — накат соберёт с MR аддона
        self.assertIn(f"{ADDON}!346", body)
        # новый push задачи в аддон — ссылка двигается коммитом поверх, MR уже есть
        self.mrs = [{"iid": 2950}]
        self.assertEqual(self._bump("c" * 40), "adas/mw/adcu/adcu_soc_sw!2950")
        self.assertEqual(self._link(), "c" * 40)
        self.assertEqual(_git(self.origin, "rev-list", "--count", "master..orc/ADAS-55840"), "2")
        self.assertEqual(len(self.created), 1)
        # тот же коммит — нового коммита нет
        self._bump("c" * 40)
        self.assertEqual(_git(self.origin, "rev-list", "--count", "master..orc/ADAS-55840"), "2")

    def test_not_a_submodule_repo(self):
        with mock.patch("orchestrator.agents.care.ride.ride_pin.sub_paths", return_value={}):
            self.assertEqual(land.sub_bump_mr(self.ctx, "adas/other", "b", "d" * 40, "K-1", "t"), "")
        self.assertEqual(self.created, [])


if __name__ == "__main__":
    unittest.main()
