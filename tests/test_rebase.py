"""GitService.rebase_onto: конфликт в lockfile (merge=binary) — механически; в коде — откат."""

import json
import os
import subprocess
import tempfile
import unittest

from orchestrator.core.services.vcs.git import GitService, Worktree
from orchestrator.core.services.fakes import FakeGitlab

LOCK = {"requires": ["a/1.0", "rcta/0.5.4", "x/1", "y/1", "z/1", "local_map_builder/0.4.11", "b/2.0"]}


def g(repo, *a):
    return subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True, text=True).stdout


def write(repo, name, text):
    p = os.path.join(repo, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def lock(**repl):
    d = json.loads(json.dumps(LOCK))
    d["requires"] = [repl.get(x.split("/")[0], x) for x in d["requires"]]
    return json.dumps(d, indent=4) + "\n"


class TestRebase(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="rb_")
        g(self.repo, "init", "-q", "-b", "master")
        g(self.repo, "config", "user.email", "t@t")
        g(self.repo, "config", "user.name", "t")
        write(self.repo, ".gitattributes", "conan/conan.lock merge=binary\n")
        write(self.repo, "conan/conan.lock", lock())
        write(self.repo, "src/a.cpp", "int a = 1;\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "base")
        g(self.repo, "checkout", "-qb", "feature")
        self.git = GitService(settings=None, gitlab=FakeGitlab([]))

    def _target(self, **files):
        g(self.repo, "checkout", "-q", "master")
        for name, text in files.items():
            write(self.repo, name, text)
        g(self.repo, "commit", "-qam", "master moves")
        sha = g(self.repo, "rev-parse", "HEAD").strip()
        g(self.repo, "checkout", "-q", "feature")
        return sha

    def _wt(self):
        return Worktree(
            path=self.repo, branch="feature", repo=self.repo, remote_sha=g(self.repo, "rev-parse", "HEAD").strip()
        )

    def test_lockfile_conflict_is_merged_both_sides_kept(self):
        write(self.repo, "conan/conan.lock", lock(local_map_builder="local_map_builder/0.4.13"))
        g(self.repo, "commit", "-qam", "bump lmb")
        target = self._target(**{"conan/conan.lock": lock(rcta="rcta/0.5.5")})
        ok, note = self.git.rebase_onto(self._wt(), target)
        self.assertTrue(ok, note)
        got = json.loads(open(os.path.join(self.repo, "conan/conan.lock")).read())["requires"]
        self.assertIn("rcta/0.5.5", got)
        self.assertIn("local_map_builder/0.4.13", got)
        self.assertEqual(g(self.repo, "rev-list", "--count", f"{target}..HEAD").strip(), "1")

    def test_code_conflict_aborts_branch_untouched(self):
        write(self.repo, "src/a.cpp", "int a = 2;\n")
        g(self.repo, "commit", "-qam", "feature edit")
        before = g(self.repo, "rev-parse", "HEAD").strip()
        target = self._target(**{"src/a.cpp": "int a = 3;\n"})
        ok, note = self.git.rebase_onto(self._wt(), target)
        self.assertFalse(ok)
        self.assertIn("src/a.cpp", note)
        self.assertEqual(g(self.repo, "rev-parse", "HEAD").strip(), before)
        self.assertEqual(g(self.repo, "status", "--porcelain").strip(), "")

    def test_shallow_clone_gets_history_before_rebase(self):
        """clone-on-demand — depth 1: без общей истории rebase «конфликтует» во всех файлах."""
        write(self.repo, "src/b.cpp", "int b;\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "add b")
        self._target(**{"src/a.cpp": "int a = 5;\n"})
        clone = tempfile.mkdtemp(prefix="rbs_")
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", "--branch", "feature", f"file://{self.repo}", clone], check=True
        )
        g(clone, "config", "user.email", "t@t")
        g(clone, "config", "user.name", "t")
        wt = Worktree(path=clone, branch="feature", repo=clone, remote_sha=g(clone, "rev-parse", "HEAD").strip())
        tsha = self.git.fetch_ref(wt, "master")
        self.assertEqual(g(clone, "rev-parse", "--is-shallow-repository").strip(), "false")
        ok, note = self.git.rebase_onto(wt, tsha)
        self.assertTrue(ok, note)
        self.assertEqual(g(clone, "rev-list", "--count", f"{tsha}..HEAD").strip(), "1")

    def test_merge_start_splits_lockfile_code_and_deleted(self):
        write(self.repo, "conan/conan.lock", lock(local_map_builder="local_map_builder/0.4.13"))
        write(self.repo, "src/a.cpp", "int a = 2;\n")
        g(self.repo, "commit", "-qam", "feature")
        target = self._target(**{"conan/conan.lock": lock(rcta="rcta/0.5.5"), "src/a.cpp": "int a = 3;\n"})
        wt = self._wt()
        ok, code, deleted, locks, note = self.git.merge_start(wt, target)
        self.assertTrue(ok, note)
        self.assertEqual(code, ["src/a.cpp"])
        self.assertEqual(self.git.conflict_markers(wt, code), ["src/a.cpp"])
        write(self.repo, "src/a.cpp", "int a = 23;\n")  # «модель» разрешила
        self.assertEqual(self.git.conflict_markers(wt, code), [])
        self.assertTrue(self.git.merge_finish(wt, "Merge"))
        self.assertEqual(g(self.repo, "rev-list", "--parents", "-n1", "HEAD").count(" "), 2)  # merge-коммит
        got = json.loads(open(os.path.join(self.repo, "conan/conan.lock")).read())["requires"]
        self.assertIn("rcta/0.5.5", got)
        self.assertIn("local_map_builder/0.4.13", got)

    def test_merge_unmergeable_lockfile_goes_to_lock_update(self):
        write(self.repo, "conan/conan.lock", lock(rcta="rcta/0.5.6"))
        g(self.repo, "commit", "-qam", "feature bumps rcta")
        target = self._target(**{"conan/conan.lock": lock(rcta="rcta/0.5.5")})
        wt = self._wt()
        ok, code, deleted, locks, _ = self.git.merge_start(wt, target)
        self.assertTrue(ok)
        self.assertEqual((code, deleted, locks), ([], [], ["conan/conan.lock"]))
        self.assertEqual(self.git.conflict_markers(wt, locks), [])  # сторона MR, без маркеров
        self.assertIn("rcta/0.5.6", open(os.path.join(self.repo, "conan/conan.lock")).read())

    def test_merge_deleted_in_mr_is_removed(self):
        g(self.repo, "rm", "-q", "src/a.cpp")
        g(self.repo, "commit", "-qm", "drop a")
        target = self._target(**{"src/a.cpp": "int a = 9;\n"})
        wt = self._wt()
        ok, code, deleted, locks, _ = self.git.merge_start(wt, target)
        self.assertTrue(ok)
        self.assertEqual((code, deleted), ([], ["src/a.cpp"]))
        self.assertTrue(self.git.merge_finish(wt, "Merge", remove=deleted))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "src/a.cpp")))
        self.assertEqual(g(self.repo, "status", "--porcelain").strip(), "")

    def test_clean_rebase(self):
        write(self.repo, "src/b.cpp", "int b;\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "add b")
        target = self._target(**{"src/a.cpp": "int a = 5;\n"})
        ok, note = self.git.rebase_onto(self._wt(), target)
        self.assertTrue(ok, note)
        self.assertEqual(open(os.path.join(self.repo, "src/a.cpp")).read(), "int a = 5;\n")


if __name__ == "__main__":
    unittest.main()
