"""fix_pipeline: пустой MR не трогаем; отставший — ребейз."""

import os
import tempfile
import unittest
import unittest.mock
from types import SimpleNamespace

from orchestrator.agents import fix_pipeline as FP
from orchestrator.core.context import Context, Logger
from orchestrator.core.errors import SkipItem
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab

MR = {"id": "g/p!1", "project": "g/p", "title": "t", "author": "me", "mine": True, "threads": [], "target": "master",
      "behind": True, "ci": {"status": "success"}, "diff": ""}


class TestFixPipeline(unittest.TestCase):
    def _ctx(self, mr):
        tmp = tempfile.mkdtemp(prefix="fp_")
        os.makedirs(os.path.join(tmp, "traces"))
        gl = FakeGitlab([mr])
        ctx = Context(Settings({"workspace": tmp, "state_dir": tmp}), SimpleNamespace(gitlab=gl, git=None),
                      Ledger(os.path.join(tmp, "ledger.sqlite3")), Logger(quiet=True))
        ctx.lockdir = tmp
        return ctx, gl

    def test_empty_mr_is_skipped_not_rebased(self):
        ctx, gl = self._ctx({**MR, "empty": True})
        with self.assertRaises(SkipItem) as e:
            FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertIn("нет изменений", str(e.exception))
        self.assertEqual(gl.rebased, [])

    def test_behind_mr_is_rebased(self):
        ctx, gl = self._ctx(MR)
        with unittest.mock.patch.object(FP, "lockdir", return_value=tempfile.mkdtemp()):
            out = FP.fix_pipeline_one(ctx, gl.get_mr("g/p!1"))
        self.assertEqual(out["actions"], ["rebase"])



if __name__ == "__main__":
    unittest.main()
