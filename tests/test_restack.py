"""fix-pipeline restack: MR стоял на другом MR, тот влит squash-ем — свой дифф одним коммитом на target (09.12 lmb!202)."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.ci import restack as RS
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.services.fakes import FakeGitlab
from orchestrator.core.services.vcs.git import Worktree
from orchestrator.core.settings import Settings


def sh(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def write(cwd, name, text):
    with open(os.path.join(cwd, name), "w") as f:
        f.write(text)


class _Git:
    """GitService на локальном origin: чекаут ветки MR и fetch из него."""

    def __init__(self, origin, root):
        self.origin, self.root = origin, root

    def prepared_checkout(self, project, branch):
        wt = os.path.join(self.root, "wt")
        subprocess.run(["git", "clone", "-q", "-b", branch, self.origin, wt], check=True)
        sh(wt, "config", "user.name", "orc")
        sh(wt, "config", "user.email", "orc@x")
        return Worktree(path=wt, branch=branch, repo=wt, project=project, remote_sha=sh(wt, "rev-parse", "HEAD"))

    def fetch_ref(self, wt, ref):
        sh(wt.path, "fetch", "-q", "origin", ref)
        return sh(wt.path, "rev-parse", "FETCH_HEAD")


class TestRestack(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.origin = os.path.join(tmp, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", self.origin], check=True)
        w = os.path.join(tmp, "w")
        subprocess.run(["git", "clone", "-q", self.origin, w], check=True, capture_output=True)
        sh(w, "config", "user.name", "dev")
        sh(w, "config", "user.email", "dev@x")
        sh(w, "checkout", "-q", "-b", "master")
        write(w, "a.txt", "1\n")
        sh(w, "add", ".")
        sh(w, "commit", "-q", "-m", "init")
        sh(w, "push", "-q", "origin", "master")
        # A — база (два коммита), B — поверх A (свой коммит + merge A после правки по ревью)
        sh(w, "checkout", "-q", "-b", "A")
        write(w, "a.txt", "1\nA\n")
        sh(w, "commit", "-qam", "A1")
        sh(w, "checkout", "-q", "-b", "B")
        write(w, "b.txt", "B\n")
        sh(w, "add", ".")
        sh(w, "commit", "-q", "-m", "ADAS-2: своё")
        sh(w, "checkout", "-q", "A")
        write(w, "c.txt", "review\n")
        sh(w, "add", ".")
        sh(w, "commit", "-q", "-m", "A: review")
        self.tip = sh(w, "rev-parse", "HEAD")
        sh(w, "checkout", "-q", "B")
        sh(w, "merge", "-q", "--no-edit", "A")
        sh(w, "push", "-q", "origin", "A", "B")
        sh(w, "push", "-q", "origin", f"{self.tip}:refs/merge-requests/1/head")
        # A влит в master squash-ем, master ушёл дальше
        sh(w, "checkout", "-q", "master")
        sh(w, "merge", "-q", "--squash", "A")
        sh(w, "commit", "-q", "-m", "A (squash)")
        write(w, "d.txt", "other\n")
        sh(w, "add", ".")
        sh(w, "commit", "-q", "-m", "other work")
        sh(w, "push", "-q", "origin", "master")
        self.w = w
        self.gl = FakeGitlab([{"id": "g/p!2", "project": "g/p", "branch": "B", "target": "master"}])
        self.gl.merged_mrs = {"g/p": [{"ref": "g/p!1", "sha": self.tip, "target": "master", "branch": "A"}]}
        head = sh(self.origin, "rev-parse", "B")
        self.gl.commits = {"g/p!2": sh(self.origin, "rev-list", f"master..{head}").split() + [self.tip]}
        self.gl.ancestry = (
            lambda project, a, b: subprocess.run(
                ["git", "-C", self.origin, "merge-base", "--is-ancestor", a, b]
            ).returncode
            == 0
        )
        self.mr = {"id": "g/p!2", "project": "g/p", "branch": "B", "target": "master", "sha": head}
        self.ctx = Context(
            Settings({}),
            SimpleNamespace(gitlab=self.gl, git=_Git(self.origin, tmp)),
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
        )

    def _push(self, ctx, mr, wt, what="", **kw):
        sh(wt.path, "push", "-q", "--force-with-lease=B:" + wt.remote_sha, "origin", "HEAD:B")
        return True

    def test_squashed_base_found_and_branch_rebuilt(self):
        arg = RS.need_restack(self.ctx, self.gl, self.mr)
        self.assertEqual(arg, {"base": "g/p!1", "tip": self.tip, "target": "master"})
        with mock.patch.object(RS.land, "push", self._push):
            ok, note = RS.restack_branch(self.ctx, self.mr, arg)
        self.assertTrue(ok, note)
        new = sh(self.origin, "rev-parse", "B")
        self.assertEqual(
            sh(self.origin, "rev-parse", f"{new}~1"), sh(self.origin, "rev-parse", "master")
        )  # один коммит
        self.assertEqual(sh(self.origin, "log", "-1", "--format=%s", new), "ADAS-2: своё")
        self.assertEqual(sh(self.origin, "diff", "--name-only", "master", new), "b.txt")  # только своё

    def test_description_forgets_merged_base(self):
        arg = RS.need_restack(self.ctx, self.gl, self.mr)
        self.ctx.report = lambda *a, **k: None
        with (
            mock.patch.object(RS.land, "push", self._push),
            mock.patch("orchestrator.agents.autofix.describe._update_description") as upd,
        ):
            RS.do_restack(self.ctx, self.gl, self.mr, arg)
        notes = upd.call_args.args[2]
        self.assertIn("g/p!1 уже влит в master", notes[0])

    def test_merge_commit_base_is_left_to_rebase(self):
        self.gl.ancestry = lambda project, a, b: True  # база влита merge-коммитом
        self.assertEqual(RS.need_restack(self.ctx, self.gl, self.mr), {})
        self.gl.ancestry = lambda project, a, b: False
        self.assertEqual(RS.need_restack(self.ctx, self.gl, self.mr), {})  # этот head уже проверен


if __name__ == "__main__":
    unittest.main()
