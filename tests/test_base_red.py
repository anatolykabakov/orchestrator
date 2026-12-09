"""Красные тесты, которые красные и на базе без правки, не блокируют push (01.12 ADAS-55754, parking_node:
UnchangedIviOutputs_AreNotResent красный в окружении демона и на чистом develop — задача встала «не пушу»)."""

import os
import subprocess
import tempfile
import unittest
from unittest import mock

from orchestrator.core.services.vcs import build_gate as B

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def _log(*cases, compile_error=False):
    if compile_error:
        return "x.cpp:1:2: error: no match for 'operator!='\n"
    body = "".join(f"[  FAILED  ] {c} (3 ms)\n" for c in cases)
    body += "".join(f"[  FAILED  ] {c}\n" for c in cases)
    return body + "The following tests FAILED:\n\t  1 - node_test (Failed)\n"


class BaseRedTest(unittest.TestCase):
    def setUp(self):
        B._BASE_CACHE.clear()
        B.BASE_RED.clear()
        self.wt = tempfile.mkdtemp()
        run = lambda *a: subprocess.run(
            ["git", "-C", self.wt, *a], check=True, capture_output=True, env={**os.environ, **ENV}  # noqa: E731
        )
        run("init", "-q")
        with open(os.path.join(self.wt, "a.txt"), "w") as f:
            f.write("a")
        run("add", "a.txt")
        run("commit", "-qm", "base")
        self.builds = []  # каталоги, где «собирали»

    def _fake(self, base_log, base_ok=False):
        def build_ok(settings, project, wt, log=None, require=False, test_filter=""):
            self.builds.append(wt)
            self.assertTrue(os.path.exists(os.path.join(wt, "a.txt")))  # база — настоящий чекаут sha
            B._LAST_LOG[project] = os.path.join(wt, "base.log")
            with open(B._LAST_LOG[project], "w") as f:
                f.write(base_log)
            return base_ok

        return build_ok

    def _check(self, now_log, base_log, base_ok=False):
        with mock.patch.object(B, "build_ok", self._fake(base_log, base_ok)):
            return B.base_red({}, "g/pn", self.wt, now_log)

    def test_failed_cases_parsed_once(self):
        self.assertEqual(B.failed_cases(_log("S.A", "P/S.B/1")), ["S.A", "P/S.B/1"])

    def test_same_failures_on_base_do_not_block(self):
        self.assertEqual(self._check(_log("Smoke.Ivi"), _log("Smoke.Ivi", "Smoke.Other")), ["Smoke.Ivi"])
        self.assertNotEqual(self.builds[0], self.wt)  # база — в отдельном каталоге, не в чекауте правки
        self.assertFalse(os.path.exists(self.builds[0]))  # и убрана после

    def test_new_failure_blocks(self):
        self.assertEqual(self._check(_log("Smoke.Ivi", "Contract.Eq"), _log("Smoke.Ivi")), [])

    def test_green_or_broken_base_blocks(self):
        self.assertEqual(self._check(_log("Smoke.Ivi"), "", base_ok=True), [])
        B._BASE_CACHE.clear()
        self.assertEqual(self._check(_log("Smoke.Ivi"), _log(compile_error=True)), [])

    def test_base_built_once_per_sha(self):
        self._check(_log("Smoke.Ivi"), _log("Smoke.Ivi"))
        self._check(_log("Smoke.Ivi"), _log("Smoke.Ivi"))
        self.assertEqual(len(self.builds), 1)

    def test_land_check_passes_and_names_tests(self):
        def build_ok(settings, project, wt, log=None, require=False, test_filter=""):
            B._LAST_LOG[project] = os.path.join(tempfile.mkdtemp(), "now.log")
            with open(B._LAST_LOG[project], "w") as f:
                f.write(_log("Smoke.Ivi"))
            return False

        with (
            mock.patch.object(B, "build_ok", build_ok),
            mock.patch.object(B, "build_configured", return_value=True),
            mock.patch.object(B, "precommit_fix"),
            mock.patch.object(B, "base_red", return_value=["Smoke.Ivi"]),
            mock.patch("orchestrator.core.services.vcs.clang_format.format_changed"),
        ):
            self.assertEqual(B.land_check({}, "g/pn", self.wt), "")
        self.assertEqual(B.BASE_RED["g/pn"], ["Smoke.Ivi"])

    def test_red_reason_in_log_line_not_tail(self):
        r = subprocess.CompletedProcess(
            "x", 8, stdout=_log("Smoke.Ivi") + "[ 61%] Built target pn_format_check\n", stderr=""
        )
        lines = []
        log = mock.Mock(info=lines.append)
        with (
            mock.patch.object(B, "_bounded", return_value=r),
            mock.patch.object(B, "verify_cmd", return_value=("true", "")),
            mock.patch.object(B, "_save_build_log", return_value=""),
        ):
            B.build_ok({}, "g/pn", self.wt, log, require=True)
        red = [x for x in lines if "КРАСНЫЙ" in x][0]
        self.assertIn("упали тесты: node_test", red)
        self.assertNotIn("format_check", red)


class MrBodyBaseRedTest(unittest.TestCase):
    def test_how_checked_names_base_red_once(self):
        from orchestrator.agents.task.render import mr_body

        res = [{"repo": "g/pn", "summary": f"шаг {i}", "action": "", "title": "", "status": ""} for i in range(3)]
        body = mr_body("ADAS-1", res, [1, 2, 3], [1, 2, 3], {}, base_red=["Smoke.Ivi"])
        self.assertEqual(body.count("Smoke.Ivi"), 1)
        self.assertNotIn("зелёный перед push", body)
        self.assertIn("зелёный перед push", mr_body("ADAS-1", res, [1, 2, 3], [1, 2, 3], {}))


if __name__ == "__main__":
    unittest.main()
