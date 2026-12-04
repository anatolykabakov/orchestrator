"""Указатель подмодуля, откатанный ботом CI, возвращается к развилке; тронутый человеком — нет."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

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
        ch = [
            {"new_path": "sub", "diff": "-Subproject commit 1\n+Subproject commit 2"},
            {"new_path": "a.txt", "diff": "-a\n+b"},
        ]
        self.assertEqual(subdrift.gitlinks_changed(ch), ["sub"])

    def test_bot_forward_move_kept_backward_restored(self):
        """30.11 adcu!3006: коммит бота нёс указатель ВПЕРЁД (ветка atom_addon!336) — его не возвращаем."""
        self._bot_moves_sub()
        forward = lambda p, new, old: False  # noqa: E731 — new не предок old
        self.assertEqual(subdrift.restore(self.w, "feat", "master", ["sub"], rollback=forward), ([], ""))
        back = lambda p, new, old: True  # noqa: E731
        self.assertEqual(subdrift.restore(self.w, "feat", "master", ["sub"], rollback=back)[0], ["sub"])


class TestSubFollow(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.origin = os.path.join(self.root, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", self.origin], check=True)
        self.w = os.path.join(self.root, "w")
        subprocess.run(["git", "clone", "-q", self.origin, self.w], check=True)
        g(self.w, "config", "user.email", "me@x")
        g(self.w, "config", "user.name", "Me")
        with open(os.path.join(self.w, ".gitmodules"), "w") as f:
            f.write('[submodule "dep"]\n\tpath = dep\n\turl = git@gitlab.int:adas/mw/adcu/ft_project_atom_addon.git\n')
        g(self.w, "add", ".gitmodules")
        g(self.w, "update-index", "--add", "--cacheinfo", "160000," + "a" * 40 + ",dep")
        g(self.w, "commit", "-qm", "base")
        g(self.w, "push", "-q", "origin", "HEAD:master")
        g(self.w, "checkout", "-qb", "orc/ADAS-1")
        g(self.w, "update-index", "--cacheinfo", "160000," + "b" * 40 + ",dep")  # указатель на ветку MR подмодуля
        g(self.w, "commit", "-qm", "bump dep")
        g(self.w, "push", "-q", "origin", "HEAD:orc/ADAS-1")

    def _gl(self, mrs, on_target=False, ahead=True):
        def is_ancestor(project, a, b):
            if b == "master":
                return on_target
            return ahead

        return SimpleNamespace(
            default_branch=lambda p: "master",
            is_ancestor=is_ancestor,
            _enc=lambda p: p.replace("/", "%2F"),
            cli=SimpleNamespace(json=lambda method, url: mrs),
        )

    def _plan(self, gl):
        return subdrift.follow_plan(self.w, "orc/ADAS-1", "master", ["dep"], gl, "adas/mw/adcu/adcu_soc_sw", "ADAS-1")

    def test_sub_project_forms(self):
        self.assertEqual(subdrift.sub_project(self.w, "origin/orc/ADAS-1", "dep"), "adas/mw/adcu/ft_project_atom_addon")
        with open(os.path.join(self.w, ".gitmodules"), "w") as f:
            f.write('[submodule "x"]\n\tpath = x\n\turl = ../../core/lib.git\n')
        g(self.w, "add", ".gitmodules")
        g(self.w, "commit", "-qm", "rel")
        self.assertEqual(subdrift.sub_project(self.w, "HEAD", "x", "adas/mw/adcu/adcu_soc_sw"), "adas/core/lib")

    def test_merged_mr_moves_to_merge_commit(self):
        mrs = [{"iid": 336, "state": "merged", "merge_commit_sha": "c" * 40, "squash_commit_sha": "d" * 40}]
        plan = self._plan(self._gl(mrs))
        self.assertEqual([(x["path"], x["new"]) for x in plan], [("dep", "c" * 40)])
        self.assertIn("ft_project_atom_addon!336 влит", plan[0]["why"])
        sha = subdrift.commit_pointers(self.w, "orc/ADAS-1", [("dep", "c" * 40)], "Подмодули — за их MR")
        g(self.w, "fetch", "-q", "origin")
        self.assertEqual(g(self.w, "ls-tree", "origin/orc/ADAS-1", "dep").split()[2], "c" * 40)
        self.assertTrue(sha)

    def test_open_same_task_follows_head_other_task_left(self):
        mine = [{"iid": 5, "state": "opened", "sha": "e" * 40, "title": "ADAS-1: rule", "source_branch": "x"}]
        self.assertEqual([x["new"] for x in self._plan(self._gl(mine))], ["e" * 40])
        other = [{"iid": 6, "state": "opened", "sha": "e" * 40, "title": "ADAS-2: other", "source_branch": "y"}]
        self.assertEqual(self._plan(self._gl(other)), [])

    def test_closed_or_orphan_reported_on_target_skipped(self):
        closed = self._plan(self._gl([{"iid": 7, "state": "closed"}]))
        self.assertEqual((closed[0]["new"], "закрыт без мержа" in closed[0]["why"]), ("", True))
        self.assertIn("осиротел", self._plan(self._gl([]))[0]["why"])
        self.assertEqual(self._plan(self._gl([], on_target=True)), [])


if __name__ == "__main__":
    unittest.main()
