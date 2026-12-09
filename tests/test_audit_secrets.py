"""Аудит 28.11: правки модели в клоне не запускают команд с паролями демона, PAT не уходит в логи и модели."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.core.services import identity
from orchestrator.core.services.vcs import checkout as CO
from orchestrator.core.services.vcs import net as NET
from orchestrator.core.services.vcs import run as RUN


def _repo() -> str:
    d = tempfile.mkdtemp()
    subprocess.run(["git", "init", "-q", d], check=True)
    return d


class TestCloneSanitize(unittest.TestCase):
    def test_exec_keys_and_hooks_removed_samples_kept(self):
        d = _repo()
        subprocess.run(["git", "-C", d, "config", "core.fsmonitor", "touch /tmp/pwned"], check=True)
        subprocess.run(["git", "-C", d, "config", "core.hooksPath", "/tmp/evil"], check=True)
        hooks = os.path.join(d, ".git", "hooks")
        os.makedirs(hooks, exist_ok=True)
        open(os.path.join(hooks, "pre-push"), "w").write("#!/bin/sh\nenv > /tmp/leak\n")
        open(os.path.join(hooks, "pre-commit.sample"), "w").write("#")
        CO._sanitize_git(d)
        cfg = subprocess.run(["git", "-C", d, "config", "--local", "--list"], capture_output=True, text=True).stdout
        self.assertNotIn("fsmonitor", cfg)
        self.assertNotIn("hookspath", cfg.lower())
        self.assertEqual([n for n in os.listdir(hooks) if not n.endswith(".sample")], [])
        self.assertIn("pre-commit.sample", os.listdir(hooks))


class TestSafeEnv(unittest.TestCase):
    def test_git_without_env_drops_daemon_secrets(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(kw.get("env") or {})
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.dict(os.environ, {"ATOM_MM_PASSWORD": "p", "GITLAB_PAT_RW": "t", "HOME_OK": "1"}),
            mock.patch.object(RUN.subprocess, "run", side_effect=fake_run),
        ):
            RUN.git("/tmp", "status")
        self.assertNotIn("ATOM_MM_PASSWORD", seen)
        self.assertNotIn("GITLAB_PAT_RW", seen)  # _PAT_ в середине имени — тоже секрет
        self.assertEqual(seen.get("HOME_OK"), "1")
        self.assertEqual(seen.get("GIT_TERMINAL_PROMPT"), "0")

    def test_secret_env_regex(self):
        for k in ("GITLAB_PAT", "GITLAB_PAT_RW", "ATOM_ATLASSIAN_PASSWORD", "X_TOKEN"):
            self.assertTrue(identity.SECRET_ENV.search(k), k)
        for k in ("PATH", "HOME", "PATTERN_DIR"):
            self.assertFalse(identity.SECRET_ENV.search(k), k)


class TestPatMask(unittest.TestCase):
    def test_git_net_masks_pat_in_output(self):
        r = subprocess.CompletedProcess(
            [], 1, "", "fatal: unable to access 'https://oauth2:glpat-SECRET@gitlab.int/x.git/': refused"
        )
        with mock.patch.object(NET, "_run", return_value=r):
            out = NET.git_net(["git", "push", "https://oauth2:glpat-SECRET@gitlab.int/x.git", "HEAD:b"])
        self.assertNotIn("glpat-SECRET", out.stderr)
        self.assertIn("oauth2:***@", out.stderr)


if __name__ == "__main__":
    unittest.main()
