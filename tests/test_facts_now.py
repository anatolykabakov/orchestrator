"""Бэклог 29.11 №2: «Факты сейчас» — состояние MR (и влитые), CI head, файлы диффа, ветка клона и где его HEAD."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.shared import session as T


def g(*a, cwd):
    return subprocess.run(
        ["git", *a],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    ).stdout.strip()


class TestFactsNow(unittest.TestCase):
    def test_states_ci_files_and_clone_position(self):
        d = tempfile.mkdtemp()
        g("init", "-q", "-b", "orc/ADAS-1", cwd=d)
        g("commit", "-q", "--allow-empty", "-m", "a", cwd=d)
        a = g("rev-parse", "HEAD", cwd=d)
        g("commit", "-q", "--allow-empty", "-m", "b", cwd=d)
        b = g("rev-parse", "HEAD", cwd=d)
        g("reset", "-q", "--hard", a, cwd=d)  # клон отстал: head MR — b
        mrs = [
            {"id": "g/nav!5", "project": "g/nav", "branch": "orc/ADAS-1", "state": "opened", "sha": b, "draft": True},
            {"id": "g/spec!3", "project": "g/spec", "branch": "orc/ADAS-1-x", "state": "merged", "sha": "f" * 40},
            {"id": "g/lmb!9", "project": "g/lmb", "branch": "orc/ADAS-1", "state": "opened", "sha": "e" * 40},
        ]
        gl = SimpleNamespace(
            mrs_for_ticket=lambda key, state="opened": (
                mrs if state == "all" else [m for m in mrs if m["state"] == "opened"]
            ),
            ci=lambda mid: {"status": "failed", "failed": ["cpp_test"]} if mid == "g/nav!5" else {"status": "success"},
            changed_files=lambda mid: ["a.cpp", "b.h"],
        )
        ctx = SimpleNamespace(services=SimpleNamespace(gitlab=gl), settings={})
        paths = {"g/nav": d, "g/lmb": d}
        with mock.patch(
            "orchestrator.core.services.vcs.repo.daemon_path", side_effect=lambda st, p: paths.get(p, "/nope")
        ):
            out = T.facts_now(ctx, "opencode.session.ADAS-1")
        nav, lmb, spec = out.splitlines()  # открытые — первыми, влитые/закрытые — после
        self.assertTrue(nav.startswith("- g/nav!5 [открыт, черновик]"))
        self.assertIn("CI failed (упало: cpp_test)", nav)
        self.assertIn("в диффе файлов 2", nav)
        self.assertIn(f"клон демона на orc/ADAS-1 @ {a[:9]} — отстаёт от head MR", nav)
        self.assertIn("g/lmb!9 [открыт]", lmb)
        self.assertIn("head MR в клоне нет", lmb)
        self.assertEqual(spec, f"- g/spec!3 [влит] (orc/ADAS-1-x): head в GitLab {'f' * 9}")


if __name__ == "__main__":
    unittest.main()
