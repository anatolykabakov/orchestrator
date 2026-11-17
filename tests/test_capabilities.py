"""Реестр возможностей (agents/capabilities): ключи и строки промпта чата из записей, рамки и проверки до действия,
шаги «до закрытия» как возможности (open_items), слияние master в накатную ветку (ride_pin.update) на живом git."""

import contextlib
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents import capabilities as caps
from orchestrator.agents.care import open_items as OI
from orchestrator.agents.inbox import mm as MM
from orchestrator.agents.inbox import ride_pin as RP
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


def _ctx(settings=None, services=None, tmp=None):
    tmp = tmp or tempfile.mkdtemp()
    return Context(
        Settings(settings or {}),
        services or SimpleNamespace(),
        Ledger(os.path.join(tmp, "l.sqlite3")),
        Logger(quiet=True),
        dry_run=False,
        run_id="r1",
    )


class TestRegistry(unittest.TestCase):
    def test_chat_keys_and_prompt_lines_from_registry(self):
        self.assertEqual(
            caps.names("mm"),
            (
                "ticket",
                "do",
                "fix",
                "pin",
                "ride_update",
                "aw_task",
                "aw_migrate",
                "ride_check",
                "ride_merge",
                "wait",
                "unwait",
                "background",
            ),
        )
        self.assertEqual(caps.names("gl"), ("fix",))
        self.assertEqual(caps.names("step"), ("pin", "ride_update"))
        lines = caps.hints("mm").splitlines()
        self.assertTrue(lines[0].startswith('- `{"ticket": "<что оформить>"}`'))
        self.assertTrue(any(ln.startswith('- `{"ride_update": ') for ln in lines))
        _, acts, _ = MM.actions('```json\n{"actions": [{"ride_update": "test/2026.47.2"}, {"merge": "!1"}]}\n```')
        self.assertEqual(acts, [{"ride_update": "test/2026.47.2"}])  # чего нет в реестре — не действие

    def test_can_modes_and_checks(self):
        ctx = _ctx({"autonomy": {"ride_update": {"owner": "ask"}}})
        self.assertEqual(caps.can(ctx, "ride_update", caps.Call(arg="test/1"))[0], "ask")
        self.assertEqual(caps.can(ctx, "merge", caps.Call(arg=""))[0], "no")
        self.assertEqual(caps.can(ctx, "pin", caps.Call(arg="test/1 без пакета"))[0], "no")
        self.assertEqual(caps.can(ctx, "pin", caps.Call(arg="test/1 lmb/1.0@atom/mr-1"))[0], "auto")
        self.assertEqual(caps.can(ctx, "pin", caps.Call(arg="test/1 lmb/1.0@atom/mr-1", owner=False))[0], "ask")
        gl = caps.Call(arg="x", mr={"id": "p!1", "mine": None})
        self.assertEqual(caps.can(ctx, "fix", gl, "gl"), ("no", "правку в чужом MR не беру — это решает автор"))
        self.assertTrue(any(ln.startswith("ride_update (mm/step): я — ask") for ln in caps.table(ctx)))


class TestCapabilitySteps(unittest.TestCase):
    def setUp(self):
        self.reports = []
        self.ctx = self._mk({})

    def _mk(self, settings):
        ctx = _ctx(settings, SimpleNamespace(gitlab=SimpleNamespace(), jira=SimpleNamespace()))
        ctx.report = lambda unit, text, once="": self.reports.append(text)
        return ctx

    def _step(self, ctx, cap="ride_update"):
        OI.sync_steps(
            ctx,
            "ADAS-7",
            [{"who": "демон", "what": "влить master в test/1", "auto": True, "task": "x", "cap": cap, "arg": "test/1"}],
        )
        OI.check(ctx, {"unit": "ADAS-7"})
        return [p for p in OI.items(ctx.ledger, "ADAS-7") if p["kind"] == "step"][0]

    def test_step_runs_capability_by_code(self):
        with mock.patch.object(RP, "update", return_value={"ok": True, "sha": "abc", "commits": 3}) as up:
            p = self._step(self._mk({"autonomy": {"ride_update": {"other": "auto"}}}))
        up.assert_called_once()
        self.assertTrue(p.get("closed_at"))
        self.assertNotIn("task.resume", str(p))  # не ход модели
        self.assertIn("Влил master в `test/1` (3 коммитов из master)", self.reports[-1])

    def test_step_goes_to_me_when_autonomy_asks(self):
        # шаг — инициатива демона: рамки «другие»; по умолчанию ride_update.other = ask
        with mock.patch.object(RP, "update") as up:
            p = self._step(self.ctx)
        up.assert_not_called()
        self.assertEqual(p["owner"], "я")
        self.assertIn("по рамкам автономии (ride_update) это решаешь ты", p["what"])


def _git(cwd, *a):
    r = subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


CF = """class C:
    def requirements(self):
        self.requires("appware/2.7.0@atom/stable")
        self.requires("navigation/{nav}", force=True)
        self.requires("parking_node/{park}@atom/stable")
"""


class TestRideUpdate(unittest.TestCase):
    """Слияние master в накатную ветку на настоящем git: пин ветки сохраняется, лок перегенерируется, код-конфликт —
    отказ."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "origin")
        os.makedirs(os.path.join(self.repo, "conan"))
        _git(self.repo, "init", "-q", "-b", "master")
        _git(self.repo, "config", "user.email", "t@t")
        _git(self.repo, "config", "user.name", "t")
        self._write(nav="0.15.0@atom/stable", park="4.1.0", lock="base", src="a\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "base")
        _git(self.repo, "checkout", "-qb", "test/1")
        self._write(nav="0.14.1-61@atom/temp", park="4.1.0", lock="ride", src="a\n")
        _git(self.repo, "commit", "-qam", "ride: navigation как в прошлой накатке")
        _git(self.repo, "checkout", "-q", "master")
        self._write(nav="0.16.0@atom/stable", park="5.1.0", lock="master", src="a\n")
        _git(self.repo, "commit", "-qam", "master: navigation 0.16, parking 5.1")

    def _write(self, nav, park, lock, src):
        with open(os.path.join(self.repo, RP.CONANFILE), "w") as f:
            f.write(CF.format(nav=nav, park=park))
        with open(os.path.join(self.repo, RP.LOCK), "w") as f:
            f.write(lock + "\n")
        with open(os.path.join(self.repo, "src.txt"), "w") as f:
            f.write(src)

    def _ctx(self):
        wt = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "clone", "-q", "-b", "test/1", self.repo, wt], check=True)
        _git(wt, "config", "user.email", "t@t")
        _git(wt, "config", "user.name", "t")
        self.wt = wt
        git = SimpleNamespace(
            worktree_at_branch=lambda *a, **k: SimpleNamespace(path=wt, branch="test/1", remote_sha=""),
            temporary=lambda w: contextlib.nullcontext(w),
            rev_parse=lambda path, ref: _git(path, "rev-parse", ref).strip(),
        )
        return _ctx(services=SimpleNamespace(git=git), tmp=self.tmp)

    def _regen(self, path, out="", timeout=0):
        with open(out, "w") as f:
            f.write("regenerated\n")
        return True, ""

    def test_merge_keeps_branch_pins_and_regenerates_lock(self):
        ctx = self._ctx()
        with (
            mock.patch.object(RP, "check_graph", self._regen),
            mock.patch("orchestrator.agents.work.push", return_value=True) as push,
        ):
            r = RP.update(ctx, "test/1", ref="x")
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(r["commits"], 1)
        self.assertEqual(r["kept"], ["navigation: в master 0.16.0@atom/stable, в ветке оставлен 0.14.1-61@atom/temp"])
        cf = _git(self.wt, "show", f"HEAD:{RP.CONANFILE}")
        self.assertIn("navigation/0.14.1-61@atom/temp", cf)  # пин ветки
        self.assertIn("parking_node/5.1.0@atom/stable", cf)  # из master
        self.assertEqual(_git(self.wt, "show", f"HEAD:{RP.LOCK}"), "regenerated\n")
        self.assertEqual(len(_git(self.wt, "log", "-1", "--format=%P").split()), 2)  # коммит слияния
        push.assert_called_once()
        self.assertIn("Пины ветки оставлены поверх master:\n- navigation", RP.update_text("test/1", r))

    def test_code_conflict_refused(self):
        _git(self.repo, "checkout", "-q", "test/1")
        with open(os.path.join(self.repo, "src.txt"), "w") as f:
            f.write("ride\n")
        _git(self.repo, "commit", "-qam", "ride code")
        _git(self.repo, "checkout", "-q", "master")
        with open(os.path.join(self.repo, "src.txt"), "w") as f:
            f.write("master\n")
        _git(self.repo, "commit", "-qam", "master code")
        ctx = self._ctx()
        with mock.patch.object(RP, "check_graph", self._regen), mock.patch("orchestrator.agents.work.push") as push:
            r = RP.update(ctx, "test/1", ref="x")
        self.assertEqual(r, {"refused": "конфликт в коде, решают люди: src.txt"})
        push.assert_not_called()
        self.assertEqual(_git(self.wt, "status", "--porcelain"), "")  # merge --abort

    def test_up_to_date_refused(self):
        _git(self.repo, "checkout", "-q", "test/1")
        _git(self.repo, "merge", "-q", "--no-edit", "-X", "ours", "master")
        _git(self.repo, "checkout", "-q", "master")
        r = RP.update(self._ctx(), "test/1", ref="x")
        self.assertEqual(r, {"refused": "ветка уже содержит master"})

    def test_own_pins(self):
        base = CF.format(nav="0.15.0@atom/stable", park="4.1.0")
        ride = CF.format(nav="0.14.1-61@atom/temp", park="4.1.0")
        self.assertEqual(RP.own_pins(base, ride), ["navigation/0.14.1-61@atom/temp"])
