"""Замечание к MR наката: правка — в исходном MR задачи, коммит — перенос в ветку MR наката (agents/ride/ride_port)."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.ride import ride_port as RP
from orchestrator.agents.shared import act, status
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services import units

SRC = {"id": "g/adcu!2918", "project": "g/adcu", "branch": "orc/ADAS-1", "sha": "s1", "mine": True}
RIDE = {"id": "g/adcu!2930", "project": "g/adcu", "branch": "orc/ride-2026.47.4-ADAS-1", "mine": True}


def _git(cwd, *a):
    r = subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.led = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        self.reports = []
        units.put(self.led, "ADAS-1", "ride", {"work": {"adcu": SRC, "pkgs": []}, "done": ["2026.47.4"]})

    def ctx(self, gl=None):
        gl = gl or SimpleNamespace(get_mr=lambda mid: {**SRC, "sha": "fresh"})
        c = Context(
            Settings({}),
            SimpleNamespace(gitlab=gl, engine=object()),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        c.report = lambda target, text, once="": self.reports.append(text)
        return c


class TestSource(_Base):
    def test_ride_mr_maps_to_task_mr(self):
        got = RP.source_of(self.ctx(), RIDE)
        self.assertEqual((got["id"], got["sha"]), ("g/adcu!2918", "fresh"))
        self.assertIsNone(RP.source_of(self.ctx(), SRC))  # обычный MR — как есть
        self.assertIsNone(RP.source_of(self.ctx(), {**RIDE, "branch": "orc/ride-2026.47.4-ADAS-9"}))  # нет карточки


class TestPort(_Base):
    def setUp(self):
        super().setUp()
        self.origin = os.path.join(self.tmp, "origin")
        os.makedirs(self.origin)
        _git(self.origin, "init", "-q", "-b", "master")
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            _git(self.origin, "config", k, v)
        self._commit("a.txt", "base\n", "base")
        _git(self.origin, "checkout", "-qb", "orc/ADAS-1")
        self.before = self._commit("rc.cpp", "rc\n", "rc on aw")
        _git(self.origin, "checkout", "-q", "master")
        _git(self.origin, "checkout", "-qb", "orc/ride-2026.47.4-ADAS-1")
        self._commit("day.txt", "ride day\n", "ride branch")
        self._commit("rc.cpp", "rc\n", "rc on aw (squash)")
        _git(self.origin, "checkout", "-q", "orc/ADAS-1")
        self.after = self._commit("test.cpp", "fixed race\n", "fix test")
        _git(self.origin, "checkout", "-q", "master")
        self.base = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "clone", "-q", self.origin, self.base], check=True)

    def _commit(self, name, text, msg):
        with open(os.path.join(self.origin, name), "w") as f:
            f.write(text)
        _git(self.origin, "add", "-A")
        _git(self.origin, "commit", "-qm", msg)
        return _git(self.origin, "rev-parse", "HEAD")

    def test_new_commits_of_task_mr_land_on_ride_branch(self):
        with (
            mock.patch("orchestrator.core.services.vcs.repo.ensure_repo", return_value=self.base),
            mock.patch("orchestrator.core.services.vcs.repo.git_authurl", return_value=None),
            mock.patch("orchestrator.agents.shared.session.lockdir", return_value=self.tmp),
        ):
            self.assertEqual(RP.port(self.ctx(), RIDE, self.before, self.after), "")
        files = _git(self.origin, "ls-tree", "--name-only", "orc/ride-2026.47.4-ADAS-1").split()
        self.assertEqual(sorted(files), ["a.txt", "day.txt", "rc.cpp", "test.cpp"])


class TestRunWork(_Base):
    def test_fix_goes_to_task_mr_and_is_ported(self):
        item = {"n": 1, "task": "поправь комментарий", "to": status.gl(RIDE["id"], "t1")}
        seen = {}

        def execute(ctx, eng, sid, mr, prompt_for, tag, message_for=None, ns=()):
            seen["mr"] = mr["id"]
            return {1: {"summary": "поправил"}}, {}, "newsha", True, "sid", False

        with (
            mock.patch.object(act.land, "execute", side_effect=execute),
            mock.patch.object(act, "open_session", return_value=("sid", "")),
            mock.patch.object(act, "save_session"),
            mock.patch.object(act, "_reply"),
            mock.patch.object(RP, "port", return_value="") as port,
        ):
            out = act.run_work(self.ctx(), {"mr": RIDE, "skey": "k", "items": [item]})
        self.assertEqual(seen["mr"], "g/adcu!2918")
        port.assert_called_once()
        self.assertEqual(port.call_args[0][1]["id"], RIDE["id"])
        self.assertEqual(port.call_args[0][2:], ("fresh", "newsha"))
        self.assertTrue(out["ported"])


if __name__ == "__main__":
    unittest.main()
