"""Указатель подмодуля, откатанный ботом CI, возвращается к развилке; тронутый человеком — нет."""

import os
import subprocess
import tempfile
import unittest

from orchestrator.agents.care.mr import subdrift


def g(repo, *a, **kw):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, check=True, **kw).stdout.strip()


class TestSubdrift(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.origin = os.path.join(self.root, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", self.origin], check=True)
        self.w = os.path.join(self.root, "w")
        subprocess.run(["git", "clone", "-q", self.origin, self.w], check=True)
        g(self.w, "config", "user.email", "me@x")
        g(self.w, "config", "user.name", "Me")
        with open(os.path.join(self.w, "a.txt"), "w") as f:
            f.write("a")
        g(self.w, "add", "a.txt")
        g(self.w, "update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",sub")
        g(self.w, "commit", "-qm", "base")
        g(self.w, "push", "-q", "origin", "HEAD:master")
        g(self.w, "checkout", "-qb", "feat")
        with open(os.path.join(self.w, "a.txt"), "w") as f:
            f.write("b")
        g(self.w, "add", "a.txt")  # не -a: без каталога подмодуля -a сочло бы его удалённым
        g(self.w, "commit", "-qm", "my change")

    def _bot_moves_sub(self, author="CI Robot", digit="2"):
        g(self.w, "update-index", "--add", "--cacheinfo", "160000," + digit * 40 + ",sub")
        g(self.w, "-c", f"user.name={author}", "commit", "-qm", "style: apply lint rules")
        g(self.w, "push", "-q", "origin", "HEAD:feat")

    def test_bot_drift_restored(self):
        self._bot_moves_sub()
        fixed, sha = subdrift.restore(self.w, "feat", "master", ["sub"])
        self.assertEqual(fixed, ["sub"])
        g(self.w, "fetch", "-q", "origin")
        self.assertEqual(g(self.w, "ls-tree", "origin/feat", "sub").split()[2], "1" * 40)
        self.assertEqual(g(self.w, "show", "origin/feat:a.txt"), "b")  # остальное не тронуто

    def test_human_change_kept(self):
        self._bot_moves_sub(author="Anatoly Kabakov")
        self.assertEqual(subdrift.restore(self.w, "feat", "master", ["sub"]), ([], ""))

    def test_bot_touched_only_when_a_bot_moved_the_pointer(self):
        self._bot_moves_sub(author="Anatoly Kabakov")  # задача сама сдвинула указатель (парный MR)
        self.assertEqual(subdrift.bot_touched(self.w, "feat", "master", ["sub"]), [])
        self._bot_moves_sub(digit="3")  # потом бот CI
        self.assertEqual(subdrift.bot_touched(self.w, "feat", "master", ["sub"]), ["sub"])

    def test_gitlinks_from_changes(self):
        ch = [{"new_path": "sub", "diff": "-Subproject commit 1\n+Subproject commit 2"}, {"new_path": "a.txt", "diff": "-a\n+b"}]
        self.assertEqual(subdrift.gitlinks_changed(ch), ["sub"])


if __name__ == "__main__":
    unittest.main()
