"""Разделение MR по просьбе ревьюера (inbox/split): A — MR без вынесенных файлов, новая часть — раздельно,
если собирается сама, иначе поверх A (replay!73: «MR-A — библиотека…, MR-B — vehicle_sim/…»)."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.inbox.gitlab.models import HUMAN, SPLIT
from orchestrator.agents.inbox.gitlab.triage import _norm
from orchestrator.agents.inbox import split as S
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


def git(wt, *a):
    return subprocess.run(["git", "-C", wt, *a], capture_output=True, text=True, check=True).stdout.strip()


def write(wt, path, text):
    os.makedirs(os.path.dirname(os.path.join(wt, path)) or wt, exist_ok=True)
    with open(os.path.join(wt, path), "w") as f:
        f.write(text)


class _Gl:
    def __init__(self):
        self.created = []

    def default_branch(self, project):
        return "master"

    def create_mr(self, project, source, target, title, body=""):
        self.created.append((source, target, title, body))
        return f"{project}!99"


class TestSplit(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.origin = os.path.join(d, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", self.origin], check=True)
        self.wt = os.path.join(d, "wt")
        subprocess.run(["git", "clone", "-q", self.origin, self.wt], check=True, capture_output=True)
        git(self.wt, "config", "user.email", "t@t")
        git(self.wt, "config", "user.name", "t")
        write(self.wt, "lib/core.cpp", "v0\n")
        write(self.wt, "sim/old.cpp", "old\n")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-qm", "base")
        git(self.wt, "push", "-q", "origin", "HEAD:master")
        git(self.wt, "checkout", "-qb", "feat")
        write(self.wt, "lib/core.cpp", "v1\n")
        write(self.wt, "sim/vehicle.cpp", "new\n")
        write(self.wt, "sim/old.cpp", "changed\n")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-qm", "feat")
        self.head = git(self.wt, "rev-parse", "HEAD")
        self.gl = _Gl()
        self.ctx = Context(
            Settings({}),
            SimpleNamespace(gitlab=self.gl),
            Ledger(os.path.join(d, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        self.mr = {"id": "adas/replay!73", "project": "adas/replay", "branch": "feat", "target": "master", "title": "T"}
        self.wtobj = SimpleNamespace(path=self.wt, remote_sha=self.head)

    def _run(self, builds, fixer=None):
        pushed = {}
        with (
            mock.patch.object(S, "build_ok", side_effect=builds),
            mock.patch.object(S, "git_authurl", return_value=self.origin),
            mock.patch.object(S, "git_net", side_effect=lambda a, **k: subprocess.run(a, capture_output=True)),
            mock.patch.object(
                S,
                "push_branch",
                side_effect=lambda wt, b, log, remote: pushed.setdefault(b, git(wt, "rev-parse", "HEAD")) and True,
            ),
            mock.patch.object(
                S.work,
                "push",
                side_effect=lambda ctx, mr, wt, *a, **k: pushed.setdefault(
                    mr["branch"], git(wt.path, "rev-parse", "HEAD")
                )
                and True,
            ),
        ):
            r = S.run(
                self.ctx,
                self.mr,
                self.wtobj,
                {"paths": ["sim/"], "title": "vehicle_sim", "body": "замкнутый контур"},
                fixer=fixer,
            )
        return r, pushed

    def files(self, sha):
        return {
            f: git(self.wt, "show", f"{sha}:{f}")
            for f in git(self.wt, "ls-tree", "-r", "--name-only", sha).splitlines()
        }

    def test_stacked_when_part_does_not_build_alone(self):
        r, pushed = self._run([True, False])
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["mode"], "поверх")
        self.assertEqual(sorted(r["files"]), ["sim/old.cpp", "sim/vehicle.cpp"])
        a, b = pushed["feat"], pushed["feat-split"]
        self.assertEqual(self.files(a), {"lib/core.cpp": "v1", "sim/old.cpp": "old"})
        self.assertEqual(self.files(b), {"lib/core.cpp": "v1", "sim/old.cpp": "changed", "sim/vehicle.cpp": "new"})
        self.assertEqual(git(self.wt, "rev-parse", f"{b}^"), a)  # B поверх нового A, а не старая голова
        self.assertEqual(self.gl.created[0][:2], ("feat-split", "feat"))
        self.assertEqual(git(self.wt, "rev-parse", "--abbrev-ref", "HEAD"), "feat")
        self.assertEqual(self._run([True])[0]["ok"], False)  # повторно не режем

    def test_independent_when_part_builds_alone(self):
        r, pushed = self._run([True, True])
        self.assertEqual(r["mode"], "раздельно")
        b = pushed["feat-split"]
        self.assertEqual(self.files(b), {"lib/core.cpp": "v0", "sim/old.cpp": "changed", "sim/vehicle.cpp": "new"})
        self.assertEqual(self.gl.created[0][:2], ("feat-split", "master"))

    def test_red_a_pushes_nothing_and_restores_branch(self):
        r, pushed = self._run([False])
        self.assertFalse(r["ok"])
        self.assertEqual(pushed, {})
        self.assertEqual(git(self.wt, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.wt, "rev-parse", "--abbrev-ref", "HEAD"), "feat")
        self.assertEqual(git(self.wt, "status", "--porcelain"), "")

    def test_coder_fixes_shared_files_then_stacked(self):
        # replay!73: общий CMakeLists ссылается на вынесенное — кодер правит его, B забирает и его версию
        write(self.wt, "CMakeLists.txt", "lib\n")
        git(self.wt, "add", "-A")
        git(self.wt, "commit", "-qm", "cmake")
        self.head = git(self.wt, "rev-parse", "HEAD")
        write(self.wt, "CMakeLists.txt", "lib\nsim\n")
        git(self.wt, "commit", "-qam", "cmake sim")
        self.head = git(self.wt, "rev-parse", "HEAD")

        def fixer(files, log):
            write(self.wt, "CMakeLists.txt", "lib\n")
            return True

        r, pushed = self._run([False, True, False], fixer)
        self.assertTrue(r["ok"], r)
        a, b = pushed["feat"], pushed["feat-split"]
        self.assertEqual(self.files(a)["CMakeLists.txt"], "lib")
        self.assertNotIn("sim/vehicle.cpp", self.files(a))
        self.assertEqual(self.files(b)["CMakeLists.txt"], "lib\nsim")
        self.assertIn("CMakeLists.txt", r["files"])

    def test_norm_and_pick(self):
        v = _norm({"verdict": "split", "paths": "sim/, tools/loop.py", "title": "B"})
        self.assertEqual((v["verdict"], v["paths"]), (SPLIT, ["sim/", "tools/loop.py"]))
        self.assertEqual(_norm({"verdict": "split"})["verdict"], HUMAN)
        self.assertEqual(
            S.pick(["a/b.cpp", "sim/x.cpp", "src/PerceptionShift.cpp"], ["sim/**", "*Shift*"]),
            ["sim/x.cpp", "src/PerceptionShift.cpp"],
        )


if __name__ == "__main__":
    unittest.main()
