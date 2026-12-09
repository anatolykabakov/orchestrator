"""lint-фикс fix-pipeline: кроме clang-format — pre-commit репы по файлам MR (хуки, которых clang-format не видит)."""

import contextlib
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.ci import lint as L
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings

MR = {"id": "adas/replay!73", "project": "adas/replay", "branch": "b", "target": "master"}


class TestLintFix(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        with open(os.path.join(self.tmp, "params.json"), "w") as f:
            f.write("{}")  # без перевода строки в конце — end-of-file-fixer его добавит
        wt = SimpleNamespace(path=self.tmp)
        git = SimpleNamespace(worktree_at_branch=lambda *a, **k: wt, temporary=lambda w: contextlib.nullcontext())
        gl = SimpleNamespace(changed_files=lambda mr_id: ["params.json"])
        self.ctx = Context(
            Settings({}),
            SimpleNamespace(git=git, gitlab=gl),
            Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )

    def test_non_cxx_lint_goes_through_repo_precommit(self):
        def fake_precommit(path, files, log=None, amend=False):
            self.assertEqual(files, ["params.json"])
            with open(os.path.join(path, "params.json"), "a") as f:
                f.write("\n")

        with (
            mock.patch("orchestrator.core.services.vcs.repo.precommit_fix", side_effect=fake_precommit),
            mock.patch.object(L.land, "commit", return_value=["params.json"]) as commit,
            mock.patch.object(L.land, "push", return_value="abc"),
        ):
            files = L._lint_fix_locked(self.ctx, MR)
        self.assertEqual(files, ["params.json"])
        self.assertIn("pre-commit", commit.call_args[0][2])
        with open(os.path.join(self.tmp, "params.json")) as f:
            self.assertEqual(f.read(), "{}\n")


if __name__ == "__main__":
    unittest.main()
