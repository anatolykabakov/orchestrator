"""Ссылки на сабмодули: бамп, когда ветка MR сабмодуля ушла вперёд, и конфликт ссылки при слиянии."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.ci import bump_deps as BD
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import FakeGitlab
from orchestrator.core.services.vcs.git import GitService

MR = {"id": "g/soc!2841", "project": "g/soc", "branch": "mig", "mine": True, "sha": "h", "threads": []}
SUB = "g/addon"


def _ctx(gl, subs=(SUB,)):
    tmp = tempfile.mkdtemp()
    return Context(
        Settings({"workspace": tmp, "fix_pipeline": {"submodules": list(subs)}}),
        SimpleNamespace(gitlab=gl, git=None),
        Ledger(os.path.join(tmp, "l.sqlite3")),
        Logger(quiet=True),
        dry_run=False,
        run_id="r1",
    )


class TestSubmodulePlan(unittest.TestCase):
    def setUp(self):
        self.gl = FakeGitlab([MR])
        self.gl.subs = {("g/soc", "mig"): [{"path": "depend/atom_addon", "project": SUB, "sha": "aaaa1111"}]}
        self.gl.sub_mrs = {
            SUB: [
                {
                    "iid": 334,
                    "ref": f"{SUB}!334",
                    "sha": "bbbb2222",
                    "branch": "pool",
                    "target": "mig",
                    "author": "me",
                    "merged_sha": "",
                }
            ]
        }
        self.gl.ancestry = {(SUB, "aaaa1111", "bbbb2222"): True}
        BD._PLAN_CACHE.clear()

    def test_branch_moved_bumps_pointer(self):
        b = BD.plan(_ctx(self.gl), MR)
        self.assertEqual(
            [(x["kind"], x["name"], x["old_ver"], x["new_ver"], x["branch"]) for x in b],
            [("submodule", "depend/atom_addon", "aaaa1111", "bbbb2222", "pool")],
        )

    def test_ride_mr_is_not_bumped(self):
        # MR в ветку наката: пины ставят владельцы пакетов (adcu!2930, 19.11)
        self.assertTrue(BD.plan(_ctx(self.gl), MR))
        ride = {**MR, "id": "g/soc!2930", "target": "test/2026.47.4", "sha": "r"}
        self.assertEqual(BD.plan(_ctx(self.gl), ride), [])

    def test_pointer_on_target_branch_is_left(self):
        self.gl.ancestry[(SUB, "aaaa1111", "mig")] = True  # коммит уже в target сабмодуля
        self.assertEqual(BD.plan(_ctx(self.gl), MR), [])

    def test_not_allowed_or_ambiguous_is_left(self):
        self.assertEqual(BD.plan(_ctx(self.gl, subs=()), MR), [])
        BD._PLAN_CACHE.clear()
        self.gl.sub_mrs[SUB].append(
            {
                "iid": 335,
                "ref": f"{SUB}!335",
                "sha": "cccc3333",
                "branch": "x",
                "target": "mig",
                "author": "me",
                "merged_sha": "",
            }
        )
        self.gl.ancestry[(SUB, "aaaa1111", "cccc3333")] = True
        self.assertEqual(BD.plan(_ctx(self.gl), MR), [])

    def test_same_name_branch_tip_wins(self):
        """Ветка сабмодуля с именем ветки MR — указатель на её вершину (после ребейза тоже)."""
        self.gl.ancestry = {}
        self.gl.branches = {(SUB, "mig"): "eeee5555"}
        b = BD.plan(_ctx(self.gl), MR)
        self.assertEqual([(x["old_ver"], x["new_ver"], x["branch"]) for x in b], [("aaaa1111", "eeee5555", "mig")])

    def test_gitmodules_branch_first(self):
        """branch = … в .gitmodules — главнее одноимённой ветки."""
        self.gl.ancestry = {}
        self.gl.subs[("g/soc", "mig")][0]["branch"] = "release/x"
        self.gl.branches = {(SUB, "mig"): "eeee5555", (SUB, "release/x"): "ffff6666"}
        b = BD.plan(_ctx(self.gl), MR)
        self.assertEqual([(x["new_ver"], x["branch"]) for x in b], [("ffff6666", "release/x")])

    def test_same_name_branch_at_pointer_does_nothing(self):
        self.gl.branches = {(SUB, "mig"): "aaaa1111"}
        self.assertEqual(BD.plan(_ctx(self.gl), MR), [])

    def test_merged_mr_goes_to_its_merge_commit_not_stacked_mr(self):
        """atom_addon!328 влит, ветку удалили: указатель — на merge-коммит в master, а не на !334,
        нацеленный в удалённую ветку (был потомком по старому поиску)."""
        self.gl.commit_mr = {
            (SUB, "aaaa1111"): [{"iid": 328, "state": "merged", "merge_sha": "mmmm9999", "target": "master"}]
        }
        b = BD.plan(_ctx(self.gl), MR)
        self.assertEqual([(x["new_ver"], x["branch"]) for x in b], [("mmmm9999", "master")])

    def test_pointer_inherited_from_target_is_left(self):
        """adcu!2991, 26.11: указатель стоял так же на базе MR (пришёл из master, MR его не менял) — «влитый MR
        сабмодуля» не повод его поднимать; изменённый этим MR — поднимается, как прежде."""
        self.gl.commit_mr = {
            (SUB, "aaaa1111"): [{"iid": 341, "state": "merged", "merge_sha": "mmmm9999", "target": "master"}]
        }
        self.gl.bases = {MR["id"]: "base1"}
        self.gl.subs[("g/soc", "base1")] = [{"path": "depend/atom_addon", "project": SUB, "sha": "aaaa1111"}]
        self.assertEqual(BD.plan(_ctx(self.gl), MR), [])
        BD._PLAN_CACHE.clear()
        self.gl.subs[("g/soc", "base1")] = [{"path": "depend/atom_addon", "project": SUB, "sha": "0000beef"}]
        self.assertEqual([x["new_ver"] for x in BD.plan(_ctx(self.gl), MR)], ["mmmm9999"])

    def test_rebased_mr_followed_via_commit_mrs(self):
        """atom_addon!328 переребейзили: старого коммита нет в ветке, потомков нет — идём на новую голову MR,
        в который коммит входил (было: брался чужой !334 или ничего)."""
        self.gl.ancestry = {}  # после ребейза новая голова — не потомок
        self.gl.sub_mrs[SUB][0].update(iid=328, ref=f"{SUB}!328", sha="dddd4444", branch="mig-addon")
        self.gl.commit_mr = {(SUB, "aaaa1111"): [{"iid": 328, "state": "opened", "merge_sha": ""}]}
        b = BD.plan(_ctx(self.gl), MR)
        self.assertEqual(
            [(x["old_ver"], x["new_ver"], x["branch"]) for x in b], [("aaaa1111", "dddd4444", "mig-addon")]
        )


def _git(cwd, *a):
    return subprocess.run(
        ["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", *a], capture_output=True, text=True, check=True
    ).stdout.strip()


class TestGitlinkMerge(unittest.TestCase):
    """Обе стороны сдвинули ссылку на сабмодуль: потомок — берём его; разошлись — к человеку."""

    def setUp(self):
        root = tempfile.mkdtemp()
        self.sub = os.path.join(root, "sub")
        os.makedirs(self.sub)
        _git(self.sub, "init", "-q")
        self.c = {}
        for n in ("A", "B", "C"):
            _git(self.sub, "commit", "-q", "--allow-empty", "-m", n)
            self.c[n] = _git(self.sub, "rev-parse", "HEAD")
        _git(self.sub, "checkout", "-q", "-b", "side", self.c["A"])
        _git(self.sub, "commit", "-q", "--allow-empty", "-m", "D")
        self.c["D"] = _git(self.sub, "rev-parse", "HEAD")
        self.wt = os.path.join(root, "soc")
        os.makedirs(self.wt)
        _git(self.wt, "init", "-q", "-b", "mig")
        _git(self.wt, "config", "user.name", "t")
        _git(self.wt, "config", "user.email", "t@t")
        with open(os.path.join(self.wt, ".gitmodules"), "w") as f:
            f.write('[submodule "addon"]\n\tpath = depend/atom_addon\n\turl = ../addon.git\n')
        _git(self.wt, "add", ".gitmodules")
        self._link("A", "base")

    def _link(self, c, msg):
        _git(self.wt, "update-index", "--add", "--cacheinfo", f"160000,{self.c[c]},depend/atom_addon")
        _git(self.wt, "commit", "-q", "-m", msg)

    def _merge(self, ours, theirs):
        _git(self.wt, "checkout", "-q", "-b", "target")
        self._link(theirs, "target moved")
        _git(self.wt, "checkout", "-q", "mig")
        self._link(ours, "mr moved")
        gl = FakeGitlab([])
        gl.ancestry = (
            lambda p, a, b: subprocess.run(["git", "-C", self.sub, "merge-base", "--is-ancestor", a, b]).returncode == 0
        )
        svc = GitService(Settings({}), gl)
        return svc.merge_start(SimpleNamespace(path=self.wt, project="g/soc"), "target")

    def test_descendant_wins(self):
        ok, code, deleted, locks, note = self._merge("B", "C")  # C — потомок B
        self.assertTrue(ok, note)
        self.assertEqual(code, [])
        self.assertIn(self.c["C"], _git(self.wt, "ls-files", "-s", "depend/atom_addon"))
        self.assertEqual(_git(self.wt, "ls-files", "-u"), "")

    def test_diverged_goes_to_human(self):
        ok, code, deleted, locks, note = self._merge("B", "D")  # B и D разошлись от A
        self.assertFalse(ok)
        self.assertIn("сабмодуль depend/atom_addon", note)


if __name__ == "__main__":
    unittest.main()


class TestSuccessor(unittest.TestCase):
    def test_rebuilt_branch_head_contains_target(self):
        from orchestrator.core.settings import Settings
        from orchestrator.core.services.vcs.git import GitService

        class Cli:
            def json(self, method, path, body=None):
                if "/repository/commits/ours" in path:
                    return {"title": "[ADAS-54089]: da pool at SCHED_RR 98"}
                if "/repository/branches" in path:
                    return [{"name": "ADAS-54089/da-thread-pool", "commit": {"id": "head"}}]
                return None

        class G:
            cli = Cli()

            def _enc(self, p):
                return p

            def is_ancestor(self, proj, a, b):
                return (a, b) == ("theirs", "head")

        svc = GitService(Settings({}), G())
        self.assertEqual(svc._successor("addon", "ours", "theirs"), "head")
        G.is_ancestor = lambda self, p, a, b: False  # голова не содержит target — к человеку
        self.assertEqual(svc._successor("addon", "ours", "theirs"), "")
