"""ci_verify.snapshot_sha: чистое дерево → HEAD; правка → временный коммит, HEAD и дерево не меняются."""

import os
import subprocess
import tempfile
import unittest

from orchestrator.core.services.vcs import ci_verify as V


class TestSnapshot(unittest.TestCase):
    def test_dirty_tree_snapshot_keeps_head(self):
        d = tempfile.mkdtemp(prefix="civ_")
        g = lambda *a: subprocess.run(
            ["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", *a],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        g("init", "-q")
        open(os.path.join(d, "a"), "w").write("1")
        g("add", "-A")
        g("commit", "-qm", "i")
        head = g("rev-parse", "HEAD")
        cwd = os.getcwd()
        os.chdir(d)
        try:
            self.assertEqual(V.snapshot_sha(), head)
            open(os.path.join(d, "a"), "w").write("2")
            open(os.path.join(d, "new"), "w").write("n")
            snap = V.snapshot_sha()
        finally:
            os.chdir(cwd)
        self.assertNotEqual(snap, head)
        self.assertEqual(g("rev-parse", "HEAD"), head)
        self.assertEqual(g("show", f"{snap}:a"), "2")
        self.assertEqual(g("show", f"{snap}:new"), "n")
        self.assertEqual(g("rev-parse", f"{snap}^"), head)
        self.assertIn("M a", g("status", "--short"))  # правка на месте


if __name__ == "__main__":
    unittest.main()
