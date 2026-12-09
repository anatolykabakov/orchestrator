"""Бэклог 29.11 №4: после слияния target со сдвинутым gitlink подмодуль — на новом коммите (ADAS-55324)."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.core.services.vcs import checkout as CO


def g(*a, cwd=None):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
    "GIT_ALLOW_PROTOCOL": "file",
}


def _w(path, text):
    with open(path, "w") as f:
        f.write(text)


class TestSubmodulesAfterMerge(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        os.environ.update(ENV)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._env)))

    def test_gitlink_moved_by_target_is_checked_out(self):
        d = tempfile.mkdtemp()
        sub, sup = os.path.join(d, "sub"), os.path.join(d, "sup")
        os.makedirs(sub)
        g("init", "-q", "-b", "main", cwd=sub)
        _w(os.path.join(sub, "f"), "1")
        g("add", "f", cwd=sub)
        g("commit", "-qm", "c1", cwd=sub)
        c1 = g("rev-parse", "HEAD", cwd=sub)
        os.makedirs(sup)
        g("init", "-q", "-b", "master", cwd=sup)
        g("-c", "protocol.file.allow=always", "submodule", "add", "-q", sub, "dep", cwd=sup)
        g("commit", "-qm", "base", cwd=sup)
        g("checkout", "-qb", "mr", cwd=sup)
        _w(os.path.join(sup, "x"), "mr")
        g("add", "x", cwd=sup)
        g("commit", "-qm", "mr change", cwd=sup)
        # target сдвигает gitlink подмодуля
        _w(os.path.join(sub, "f"), "2")
        g("commit", "-qam", "c2", cwd=sub)
        c2 = g("rev-parse", "HEAD", cwd=sub)
        g("checkout", "-q", "master", cwd=sup)
        g("-C", "dep", "fetch", "-q", "origin", cwd=sup)
        g("-C", "dep", "checkout", "-q", c2, cwd=sup)
        g("commit", "-qam", "bump dep", cwd=sup)
        g("checkout", "-q", "mr", cwd=sup)
        g("-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", cwd=sup)
        self.assertEqual(g("-C", "dep", "rev-parse", "HEAD", cwd=sup), c1)
        g("merge", "-q", "--no-edit", "master", cwd=sup)  # без конфликта: gitlink меняется только в индексе
        self.assertEqual(g("-C", "dep", "rev-parse", "HEAD", cwd=sup), c1)  # вот он, старый коммит в дереве
        gl = SimpleNamespace(host=lambda: "gitlab.example", token=lambda: "x")
        os.environ["GIT_CONFIG_COUNT"] = "1"
        os.environ["GIT_CONFIG_KEY_0"], os.environ["GIT_CONFIG_VALUE_0"] = "protocol.file.allow", "always"
        CO.sync_submodules(sup, gl)
        self.assertEqual(g("-C", "dep", "rev-parse", "HEAD", cwd=sup), c2)


if __name__ == "__main__":
    unittest.main()
