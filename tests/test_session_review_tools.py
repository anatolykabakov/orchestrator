"""28.11, ревью сессий: build_check по фильтру тестов, conan_include, gitlab_grep files=true."""

import os
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.core.mcp.gitlab_tools import code as CODE
from orchestrator.core.mcp.gitlab_tools import orc as ORC
from orchestrator.core.services.vcs import build_gate as BG

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestCtestFilter(unittest.TestCase):
    """_ctest.sh: ORC_TEST_FILTER → ctest -R; под фильтр ничего не попало — красная, а не «0 тестов, зелёная»."""

    def _run(self, listing: str, flt: str):
        d = tempfile.mkdtemp()
        log = os.path.join(d, "calls")
        fake = os.path.join(d, "ctest")
        with open(fake, "w") as f:
            f.write(
                f'#!/bin/sh\necho "$@" >> {log}\ncase " $* " in *" -N "*) printf "%s\\n" "{listing}";; esac\nexit 0\n'
            )
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        script = f'source "{ROOT}/config/verify/_ctest.sh"; ctest_retry build -j 4'
        r = subprocess.run(
            ["bash", "-c", script],
            env={**os.environ, "PATH": f"{d}:{os.environ['PATH']}", "ORC_TEST_FILTER": flt},
            capture_output=True,
            text=True,
        )
        if not os.path.exists(log):
            return r.returncode, ""
        with open(log) as f:
            return r.returncode, f.read()

    def test_filter_runs_only_matching_tests(self):
        rc, calls = self._run("  Test #3: Dedup.Case", "Dedup")
        self.assertEqual(rc, 0)
        self.assertIn("-R Dedup", calls.splitlines()[-1])

    def test_filter_matching_nothing_is_red(self):
        rc, calls = self._run("Total Tests: 0", "NoSuchTest")
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls.splitlines()), 1)  # только ctest -N, прогона нет

    def test_build_ok_passes_filter_only_when_asked(self):
        seen = []

        def fake(cmd, timeout, shell, cwd, env=None):
            seen.append(env)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(BG, "verify_cmd", return_value=("bash x", "репы")),
            mock.patch.object(BG, "_bounded", side_effect=fake),
            mock.patch.object(BG, "_save_build_log"),
        ):
            self.assertTrue(BG.build_ok({}, "g/p", "/w", require=True))
            self.assertTrue(BG.build_ok({}, "g/p", "/w", require=True, test_filter="Dedup"))
        self.assertIsNone(seen[0])  # гейт перед push — без фильтра
        self.assertEqual(seen[1]["ORC_TEST_FILTER"], "Dedup")


class TestInfraFlag(unittest.TestCase):
    def test_compile_error_after_infra_retry_is_not_infra(self):
        """Аудит 28.11: попытка 0 — conan-remote, попытка 1 — ошибка компиляции: флаг «инфраструктура» не залипает."""
        runs = iter(
            [
                SimpleNamespace(returncode=1, stdout="ERROR: Remote 'atom' not available", stderr=""),
                SimpleNamespace(
                    returncode=1, stdout="src/a.cpp:3:5: error: 'x' was not declared in this scope", stderr=""
                ),
            ]
        )
        with (
            mock.patch.object(BG, "verify_cmd", return_value=("bash x", "репы")),
            mock.patch.object(BG, "_bounded", side_effect=lambda *a, **k: next(runs)),
            mock.patch.object(BG, "_save_build_log"),
            mock.patch("time.sleep"),
        ):
            self.assertFalse(BG.build_ok({"build_infra_retries": 1}, "g/p", "/w", require=True))
        self.assertNotIn("g/p", BG._LAST_INFRA)


class TestConanInclude(unittest.TestCase):
    def test_lock_versions_to_include_dirs(self):
        home = tempfile.mkdtemp()
        os.makedirs(f"{home}/p/b/adas-1/p/include")
        os.makedirs(f"{home}/p/appw-2/p/include")
        db = sqlite3.connect(f"{home}/p/cache.sqlite3")
        db.execute("CREATE TABLE packages (reference, rrev, pkgid, prev, path, timestamp, build_id, lru)")
        db.executemany(
            "INSERT INTO packages (reference, path, timestamp) VALUES (?, ?, ?)",
            [
                ("adas-spec/1.26.10@atom/stable", "b/adas-1", 2.0),
                ("appware/2.7.1@atom/stable", "appw-2", 1.0),
                ("appware/2.7.0@atom/stable", "missing-3", 3.0),
            ],
        )
        db.commit()
        clone = tempfile.mkdtemp()
        os.makedirs(f"{clone}/conan")
        with open(f"{clone}/conan/conan.lock", "w") as f:
            f.write('{"requires": ["adas-spec/1.26.10@atom/stable#abc%1", "appware/2.7.1@atom/stable#def%2"]}')
        with mock.patch.dict(os.environ, {"CONAN_HOME": home}):
            out = ORC._conan_include({"path": clone, "name": "adas"})
            self.assertIn(f"adas-spec/1.26.10@atom/stable → {home}/p/b/adas-1/p/include", out)
            self.assertNotIn("appware", out)
            out = ORC._conan_include({"name": "appware"})  # без лока — по кешу
            self.assertIn(f"appware/2.7.1@atom/stable → {home}/p/appw-2/p/include", out)
            self.assertIn("appware/2.7.0@atom/stable → в кеше нет собранного пакета", out)


class TestGitlabGrepFiles(unittest.TestCase):
    def test_files_only_counts_without_line_text(self):
        gl = SimpleNamespace(grep=lambda *a: [("a.cpp", 1, "x" * 300), ("a.cpp", 9, "y"), ("b.h", 2, "z")])
        with mock.patch.object(CODE.C, "_gl", return_value=gl):
            self.assertEqual(CODE._gitlab_grep({"project": "g/p", "query": "q", "files": "true"}), "a.cpp: 2\nb.h: 1")
            self.assertIn("a.cpp:1: xxx", CODE._gitlab_grep({"project": "g/p", "query": "q"}))


if __name__ == "__main__":
    unittest.main()
