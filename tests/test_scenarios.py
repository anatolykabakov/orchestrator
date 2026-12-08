"""Сценарии рутины без чата: откат пина сабмодуля (fusa в !2830), «падает у всех» (SysMetrics в смоуке)."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.care.mr.pipeline import ci as FP_ci
from orchestrator.agents.care.mr import scenarios as SC
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings

MR = {
    "id": "adas/mw/adcu/adcu_soc_sw!2830",
    "project": "adas/mw/adcu/adcu_soc_sw",
    "branch": "n.guzhva/aw",
    "target": "master",
    "sha": "aaff1f44",
    "mine": True,
    "author": "n.guzhva",
    "title": "appware 2.7",
    "web_url": "https://gl/2830",
}


class _Gl:
    def __init__(self):
        self.subs = {
            "aaff1f44": [
                {"path": "app/atom/fusa", "project": "adas/fusa", "sha": "15c4dec8a"},
                {"path": "depend/x", "project": "adas/x", "sha": "111"},
            ],
            "master": [
                {"path": "app/atom/fusa", "project": "adas/fusa", "sha": "8a186d918"},
                {"path": "depend/x", "project": "adas/x", "sha": "000"},
            ],
        }
        self.changed = ["app/atom/fusa", "app/common/mqtt_client.cpp"]
        self.mrs = [
            {"ref": "adas/mw/adcu/adcu_soc_sw!2889", "author": "daniil"},
            {"ref": "adas/mw/adcu/adcu_soc_sw!2835", "author": "zein"},
            {"ref": "adas/mw/adcu/adcu_soc_sw!2830", "author": "n.guzhva"},
        ]
        self.jobs_by = {
            r["ref"]: [{"name": "auto_tests::neo-6", "status": "failed", "allow_failure": False}] for r in self.mrs
        }

    def open_mrs(self):
        return [MR]

    def changed_files(self, mr_id):
        return self.changed

    def submodules(self, project, ref):
        return self.subs[ref]

    def is_ancestor(self, project, a, b):
        return (a, b) == ("15c4dec8a", "8a186d918")

    def project_mrs(self, project):
        return self.mrs

    def jobs(self, ref):
        return self.jobs_by.get(ref, [])


class TestScenarios(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.ledger = Ledger(os.path.join(tmp, "l.sqlite3"))
        self.gl = _Gl()
        self.reports = []

    def ctx(self, settings=None):
        c = Context(
            Settings(settings or {}),
            SimpleNamespace(gitlab=self.gl, git=None),
            self.ledger,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        c.report = lambda target, text, once="": self.reports.append(text)
        return c

    def test_pin_rollback_detected_and_reported_once_per_head(self):
        ctx = self.ctx()
        rolls = SC.pin_rollbacks(ctx, self.gl, MR)
        self.assertEqual(
            rolls, [{"path": "app/atom/fusa", "project": "adas/fusa", "mr_sha": "15c4dec8a", "target_sha": "8a186d918"}]
        )  # depend/x — MR его не менял
        out = SC.check(ctx, MR)
        self.assertEqual((out["rollbacks"], out["fixed"]), (1, False))
        self.assertIn("git update-index --cacheinfo 160000,8a186d918,app/atom/fusa", self.reports[0])
        self.assertTrue(
            self.ledger.done("scenario.pins", f"{MR['id']}@{MR['sha']}")
        )  # тот же head — обработчик mr.head не повторит

    def test_pin_rollback_fix_mode(self):
        ctx = self.ctx({"scenarios": {"pin_rollback": "fix"}})
        with mock.patch.object(SC, "_restore", return_value=True) as r:
            out = SC.check(ctx, MR)
        r.assert_called_once()
        self.assertTrue(out["fixed"])
        self.assertIn("вернул пины", self.reports[0])

    def test_newer_pin_is_fine(self):
        self.gl.is_ancestor = lambda p, a, b: False  # MR двигает вперёд
        self.assertEqual(SC.pin_rollbacks(self.ctx(), self.gl, MR), [])

    def test_common_failure_stops_code_fix(self):
        ctx = self.ctx()
        self.gl.ci = lambda mr_id: {"status": "failed", "failed": ["auto_tests::neo-6"], "kind": "code"}
        with mock.patch.object(FP_ci, "code_fix") as cf:
            out = FP_ci.do_ci(ctx, self.gl, MR, self.gl.ci(MR["id"]))
        cf.assert_not_called()
        self.assertEqual(out.status, "common_failure")
        self.assertIn("«auto_tests::neo-6» красная ещё в 2 MR: adcu_soc_sw!2889, adcu_soc_sw!2835", self.reports[0])
        self.assertTrue(json.loads(self.ledger.get_state("ci.failing.adas/mw/adcu/adcu_soc_sw"))["failed"])

    def test_single_other_failure_is_not_common(self):
        self.gl.jobs_by["adas/mw/adcu/adcu_soc_sw!2835"] = []
        self.assertEqual(SC.common_failure(self.ctx(), self.gl, MR, ["auto_tests::neo-6"]), "")


if __name__ == "__main__":
    unittest.main()


class TestPinFixFailure(unittest.TestCase):
    def test_restore_failure_reported_and_marked_after(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        reports = []
        ctx = Context(
            Settings({"scenarios": {"pin_rollback": "fix"}}),
            SimpleNamespace(gitlab=_Gl(), git=None),
            led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        ctx.report = lambda target, text, once="": reports.append(text)
        with mock.patch.object(SC, "_restore", side_effect=RuntimeError("index.lock")):
            out = SC.check(ctx, MR)
        self.assertFalse(out["fixed"])
        self.assertIn("вернуть сам не смог (RuntimeError: index.lock)", reports[0])
        self.assertTrue(led.done("scenario.pins", f"{MR['id']}@{MR['sha']}"))


class TestCiKindFromTrace(unittest.TestCase):
    def _gl(self, trace):
        from orchestrator.services.gitlab_api.ci import CiMixin
        from orchestrator.services.gitlab_api.base import GitlabBase

        class G(CiMixin, GitlabBase):
            def __init__(self):
                self._me = None
                self.cli = SimpleNamespace(raw=lambda m, path: trace)

            def _latest_pipeline(self, mr_id):
                return {"id": 1, "status": "failed"}

            def _failed_jobs(self, proj, pl):
                return [{"id": 7, "name": "cpp_sd_map_node"}]

        return G()

    def test_compile_error_is_code(self):
        tr = "node.h:123:26: error: 'InputStatus' does not name a type\nninja: build stopped: subcommand failed."
        self.assertEqual(self._gl(tr).ci("g/lmb!182")["kind"], "code")

    def test_runner_failure_is_infra(self):
        self.assertEqual(self._gl("ERROR: Job failed: execution took longer than 1h").ci("g/lmb!182")["kind"], "infra")

    def test_timeout_of_a_build_job_is_infra_by_failure_reason(self):
        # navigation!418, 20.11: cpp_build оборван таймаутом раннера — по имени «build» уходил кодеру
        g = self._gl("")
        g._failed_jobs = lambda proj, pl: [{"id": 7, "name": "cpp_build", "failure_reason": "job_execution_timeout"}]
        self.assertEqual(g.ci("g/nav!418")["kind"], "infra")
        g._failed_jobs = lambda proj, pl: [{"id": 7, "name": "cpp_build", "failure_reason": "script_failure"}]
        self.assertEqual(g.ci("g/nav!418")["kind"], "code")

    def test_allowed_to_fail_lint_is_red(self):
        """08.12 adcu!3047: code-style (allow_failure) красный на новых строках, pl=manual — fix-pipeline не видел."""
        from orchestrator.services.gitlab_api.ci import CiMixin

        jobs = [
            {"id": 1, "name": "code-style", "status": "failed", "allow_failure": True},
            {"id": 2, "name": "secret_detection", "status": "failed", "allow_failure": True},
            {"id": 3, "name": "build eng TDA4 SOC", "status": "manual", "allow_failure": True},
        ]
        g = self._gl("")
        g._latest_pipeline = lambda mr_id: {"id": 1, "status": "manual"}
        g._pipeline_jobs = lambda proj, pl: jobs
        g._failed_jobs = CiMixin._failed_jobs.__get__(g)
        ci = g.ci("g/adcu!3047")
        self.assertEqual((ci["status"], ci["failed"], ci["kind"]), ("failed", ["code-style"], "lint"))
