"""Реальный git во временной папке: commit_all (ревью кода H2 — в остальных тестах git подменён фейком)."""

import os
import subprocess
import tempfile
import unittest
from unittest import mock

from orchestrator.core.settings import Settings
from orchestrator.services import git as G


def sh(cwd, *a):
    return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, check=True).stdout


class TestCommitAll(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        sh(self.d, "init", "-q")
        sh(self.d, "config", "user.email", "t@t")
        sh(self.d, "config", "user.name", "t")
        open(os.path.join(self.d, "a.txt"), "w").write("1\n")
        sh(self.d, "add", "a.txt")
        sh(self.d, "commit", "-qm", "first")
        self.svc = G.GitService(Settings({}), None)
        self.wt = G.Worktree(path=self.d, branch="b", repo=self.d)

    def test_commit_returns_changed_files(self):
        open(os.path.join(self.d, "a.txt"), "w").write("2\n")
        self.assertEqual(self.svc.commit_all(self.wt, "fix"), ["a.txt"])
        self.assertIn("fix", sh(self.d, "log", "-1", "--format=%s"))

    def test_nothing_staged_is_not_reported_as_previous_commit(self):
        head = sh(self.d, "rev-parse", "HEAD").strip()
        open(os.path.join(self.d, "a.txt"), "w").write("3\n")
        with mock.patch.object(G, "stage_all", lambda path: None):  # как исключённый путь/сабмодуль
            self.assertEqual(self.svc.commit_all(self.wt, "fix"), [])
        self.assertEqual(sh(self.d, "rev-parse", "HEAD").strip(), head)


if __name__ == "__main__":
    unittest.main()
