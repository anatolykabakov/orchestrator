"""precommit_ok: хуки pre-commit репы по правке — форматтер чинит сам, красный хук блокирует пуш."""

import os
import shutil
import subprocess
import tempfile
import unittest

from orchestrator.services import precommit_ok

FMT = """repos:
  - repo: local
    hooks:
      - id: fmt
        name: fmt
        entry: sed -i s/BAD/GOOD/
        language: system
        files: \\.txt$
"""
DENY = FMT + """      - id: deny
        name: deny
        entry: bash -c '! grep -q SECRET "$@"' --
        language: system
        files: \\.txt$
"""


def _git(wt, *a):
    subprocess.run(["git", "-C", wt, *a], check=True, capture_output=True)


@unittest.skipUnless(shutil.which("pre-commit"), "нет pre-commit")
class TestPrecommit(unittest.TestCase):
    def _repo(self, cfg):
        wt = tempfile.mkdtemp(prefix="pc_")
        _git(wt, "init", "-q")
        _git(wt, "config", "user.email", "t@t")
        _git(wt, "config", "user.name", "t")
        with open(os.path.join(wt, ".pre-commit-config.yaml"), "w") as f:
            f.write(cfg)
        with open(os.path.join(wt, "a.txt"), "w") as f:
            f.write("ok\n")
        _git(wt, "add", "-A")
        _git(wt, "commit", "-q", "-m", "init")
        return wt

    def _read(self, wt):
        return open(os.path.join(wt, "a.txt")).read()

    def test_formatter_fixes_uncommitted_edit(self):
        wt = self._repo(FMT)
        with open(os.path.join(wt, "a.txt"), "w") as f:
            f.write("BAD\n")
        self.assertTrue(precommit_ok(wt))
        self.assertEqual(self._read(wt), "GOOD\n")

    def test_formatter_amends_committed_edit(self):
        wt = self._repo(FMT)
        with open(os.path.join(wt, "a.txt"), "w") as f:
            f.write("BAD\n")
        _git(wt, "commit", "-qam", "edit")
        self.assertTrue(precommit_ok(wt, ["a.txt"], amend=True))
        out = subprocess.run(["git", "-C", wt, "show", "HEAD:a.txt"], capture_output=True, text=True)
        self.assertEqual(out.stdout, "GOOD\n")  # исправление в том же коммите
        st = subprocess.run(["git", "-C", wt, "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(st.stdout.strip(), "")

    def test_red_hook_blocks(self):
        wt = self._repo(DENY)
        with open(os.path.join(wt, "a.txt"), "w") as f:
            f.write("SECRET\n")
        self.assertFalse(precommit_ok(wt))

    def test_no_config_is_noop(self):
        wt = tempfile.mkdtemp(prefix="pc_")
        self.assertTrue(precommit_ok(wt))


if __name__ == "__main__":
    unittest.main()
