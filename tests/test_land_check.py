import os
import subprocess
import tempfile
import unittest

from orchestrator.core.services.vcs.repo import land_check, save_patch


def _git(wt, *a):
    subprocess.run(["git", "-C", wt, *a], check=True, capture_output=True)


class LandCheckTest(unittest.TestCase):
    def setUp(self):
        self.wt = tempfile.mkdtemp(prefix="land_")
        _git(self.wt, "init", "-q")
        for name in ("conan.lock", "a.cpp"):
            with open(os.path.join(self.wt, name), "w") as f:
                f.write("v1\n")
        _git(self.wt, "add", "-A")
        _git(self.wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")

    def test_save_patch_keeps_checkout(self):
        # патч сохраняется ДО land_check (тот откатывает чекаут): новые файлы — в патче и на месте
        os.makedirs(os.path.join(self.wt, "pkg"))
        with open(os.path.join(self.wt, "pkg", "new.h"), "w") as f:
            f.write("x\n")
        dest = os.path.join(self.wt, "..", os.path.basename(self.wt) + ".patch")
        save_patch(self.wt, dest)
        with open(dest) as f:
            self.assertIn("pkg/new.h", f.read())
        self.assertTrue(os.path.exists(os.path.join(self.wt, "pkg", "new.h")))
        st = subprocess.run(["git", "-C", self.wt, "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertIn("?? pkg/", st)  # не застейджено

    def test_lock_edit_is_rolled_back(self):
        for name in ("conan.lock", "a.cpp"):
            with open(os.path.join(self.wt, name), "w") as f:
                f.write("v2\n")
        why = land_check(None, "g/x", self.wt)
        self.assertIn("lock", why)
        with open(os.path.join(self.wt, "a.cpp")) as f:
            self.assertEqual(f.read(), "v1\n")  # вся правка откатана

    def test_no_build_configured_is_red(self):
        with open(os.path.join(self.wt, "a.cpp"), "w") as f:
            f.write("v2\n")
        from orchestrator.core.settings import Settings

        self.assertIn("нет verify", land_check(Settings({}), "g/x", self.wt))


class LockByCiTest(unittest.TestCase):
    """adcu: lock перегенерирован для локальной сборки, но в коммит не идёт — его пишет CI conan-lock-update."""

    def _wt(self):
        wt = tempfile.mkdtemp(prefix="landlock_")
        _git(wt, "init", "-q")
        os.makedirs(os.path.join(wt, "conan"))
        for name, text in (("conan/conanfile.py", "a\n"), ("conan/conan.lock", "v1\n")):
            with open(os.path.join(wt, name), "w") as f:
                f.write(text)
        _git(wt, "add", "-A")
        _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        with open(os.path.join(wt, "conan/conanfile.py"), "w") as f:
            f.write("b\n")  # правка зависимостей
        return wt

    def _run(self, project):
        from unittest import mock

        from orchestrator.core.settings import Settings
        from orchestrator.core.services.vcs import build_gate as R  # подменяем там, где зовут

        wt = self._wt()

        def regen(project, wt, log=None):
            with open(os.path.join(wt, "conan/conan.lock"), "w") as f:
                f.write("v2\n")
            return True

        with (
            mock.patch.object(R, "lock_update", side_effect=regen),
            mock.patch.object(R, "precommit_fix"),
            mock.patch("orchestrator.core.services.vcs.clang_format.format_changed"),
            mock.patch.object(R, "build_configured", return_value=True),
            mock.patch.object(R, "build_ok", return_value=True),
        ):
            self.assertEqual(R.land_check(Settings({}), project, wt), "")
        with open(os.path.join(wt, "conan/conan.lock")) as f:
            return f.read()

    def test_adcu_lock_left_to_ci(self):
        self.assertEqual(self._run("adas/mw/adcu/adcu_soc_sw"), "v1\n")

    def test_other_repo_lock_committed(self):
        self.assertEqual(self._run("g/lmb"), "v2\n")


class BuildInfraTest(unittest.TestCase):
    """25.11 (ревью сессий ADAS-52774): сбой conan-remote/SSL до компиляции — не «сборка красная» для модели."""

    CONAN = "ERROR: Package 'x' not resolved: Remote 'atom' is not available\nSSL: UNEXPECTED_EOF_WHILE_READING\n"

    def test_infra_failure_recognised(self):
        from orchestrator.core.services.vcs.repo import infra_failure

        self.assertIn("not available", infra_failure("ok\nERROR: remote 'atom' not available in this context\n"))
        self.assertIn("database lock", infra_failure("ERROR: Conan failed to acquire database lock in 20s"))
        self.assertTrue(infra_failure("ERROR: No matching distribution found for pytest"))
        # 05.12 tsr!82: conan без профиля и полный диск — среда, не код: гейт должен повторять, а не откатывать
        self.assertIn(
            "default build profile",
            infra_failure("ERROR: The default build profile '/workspace/.conan2/profiles/default' doesn't exist\n"),
        )
        self.assertIn("No space left", infra_failure("CMake Error: writing failed: No space left on device\n"))

    def test_code_failure_is_not_infra(self):
        from orchestrator.core.services.vcs.repo import infra_failure

        self.assertEqual(infra_failure("a.cpp:3:5: error: 'x' was not declared\nConnection refused\n"), "")
        self.assertEqual(infra_failure("      1 - zmq_test (Failed)\nConnection refused\n"), "")
        self.assertEqual(infra_failure("plain failure"), "")

    def _run(self, outputs):
        from unittest import mock

        from orchestrator.core.services.vcs import build_gate as R  # подменяем там, где зовут

        calls = []

        def fake(cmd, timeout=None, shell=None, cwd=None, **_kw):
            out, code = outputs[min(len(calls), len(outputs) - 1)]
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, code, stdout=out, stderr="")

        settings = {"builds": {"g/x": "true"}, "build_infra_pause_s": 0.001, "build_infra_retries": 2}
        with (
            mock.patch.object(R, "_bounded", side_effect=fake),
            mock.patch.object(R, "_save_build_log", return_value=""),
        ):
            ok = R.build_ok(settings, "g/x", tempfile.mkdtemp(), None, require=True)
        return ok, calls

    def test_infra_retried_then_green(self):
        ok, calls = self._run([(self.CONAN, 1), ("built", 0)])
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)

    def test_code_red_not_retried(self):
        ok, calls = self._run([("a.cpp:1:1: error: boom\n", 1), ("built", 0)])
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1)

    def test_infra_persisting_reported_as_infra_not_red(self):
        from unittest import mock

        from orchestrator.core.services.vcs import build_gate as R  # подменяем там, где зовут

        wt = tempfile.mkdtemp(prefix="land_")
        _git(wt, "init", "-q")
        with open(os.path.join(wt, "a.cpp"), "w") as f:
            f.write("v1\n")
        _git(wt, "add", "-A")
        _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        with open(os.path.join(wt, "a.cpp"), "w") as f:
            f.write("v2\n")

        def fake(cmd, timeout=None, shell=None, cwd=None, **_kw):
            return subprocess.CompletedProcess(cmd, 1, stdout=self.CONAN, stderr="")

        settings = {"builds": {"g/x": "true"}, "build_infra_pause_s": 0.001, "build_infra_retries": 1}
        with (
            mock.patch.object(R, "_bounded", side_effect=fake),
            mock.patch.object(R, "_save_build_log", return_value=""),
            mock.patch.object(R, "precommit_fix", return_value=None),
            mock.patch("orchestrator.core.services.vcs.clang_format.format_changed", return_value=None),
        ):
            why = R.land_check(settings, "g/x", wt)
        self.assertTrue(why.startswith(R.INFRA_PREFIX), why)
        self.assertNotIn("сборка красная", why)


class GitReadTagTest(unittest.TestCase):
    """25.11 (ревью сессий ADAS-55322): git tag — 6 отказов shell; в git_read — только список тегов."""

    def test_tag_list_only(self):
        from unittest import mock

        from orchestrator.core.mcp import gitlab as M

        ws = tempfile.mkdtemp()
        repo = os.path.join(ws, "r")
        os.makedirs(repo)
        _git(repo, "init", "-q")
        with open(os.path.join(repo, "a"), "w") as f:
            f.write("x")
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")
        _git(repo, "tag", "v2.14.1")
        with (
            mock.patch.dict(os.environ, {"ORC_WORKSPACE": ws}),
            mock.patch("orchestrator.core.mcp.gitlab_tools.git._refresh_remote"),
        ):
            self.assertIn("v2.14.1", M._git_read({"repo": "r", "args": "tag -l 'v2.*'"}))
            self.assertTrue(M._git_read({"repo": "r", "args": "tag v9"}).startswith("ERROR"))
            self.assertTrue(M._git_read({"repo": "r", "args": "tag -d v2.14.1"}).startswith("ERROR"))
            self.assertTrue(M._git_read({"repo": "r", "args": "tag -l -d v2.14.1"}).startswith("ERROR"))
        self.assertIn("v2.14.1", subprocess.run(["git", "-C", repo, "tag"], capture_output=True, text=True).stdout)


class GitlabFileWindowTest(unittest.TestCase):
    """25.11 (ревью сессий !130, ADAS-55322): gitlab_file — окно с продолжением, явные 404/пусто."""

    def _gl(self, text=None, exc=None):
        from types import SimpleNamespace

        from orchestrator.core.services.gitlab_api.files import RepoFilesMixin

        class G(RepoFilesMixin):
            def _enc(self, p):
                return p

        def raw(method, path):
            if exc:
                raise exc
            return text

        g = G()
        g.cli = SimpleNamespace(raw=raw)
        return g

    def test_window_with_continuation(self):
        g = self._gl("\n".join("x" * 50 for _ in range(1000)))
        out = g.file("g/x", "a.cpp", "v1")
        head = out.splitlines()[0]
        self.assertTrue(head.startswith("g/x:a.cpp@v1: строки 1–"), head)
        self.assertIn("из 1000", head)
        self.assertIn("start=", head)
        self.assertLessEqual(len(out), 11_500)
        nxt = int(head.split("start=")[1].split(";")[0])
        self.assertTrue(g.file("g/x", "a.cpp", "v1", nxt).startswith(f"g/x:a.cpp@v1: строки {nxt}–"))

    def test_small_file_no_continuation(self):
        out = self._gl("a\nb\n").file("g/x", "a.cpp")
        self.assertNotIn("start=", out.splitlines()[0])
        self.assertIn("2: b", out)

    def test_empty_and_404_are_explicit(self):
        self.assertIn("файл пуст", self._gl("").file("g/x", "a.cpp"))
        import urllib.error

        e = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        self.assertIn("файла нет", self._gl(exc=e).file("g/x", "a.cpp"))


class DefaultConanVerifyTest(unittest.TestCase):
    """ADAS-55566: новая conan-репа без своего config/verify — verify по умолчанию _conan.sh, а не «нет verify»."""

    WITH_TESTS = 'options = {"build_testing": [True, False]}\n'

    def _wt(self, recipe, where="conan/conanfile.py"):
        wt = tempfile.mkdtemp(prefix="vdef_")
        if recipe is not None:
            os.makedirs(os.path.dirname(os.path.join(wt, where)), exist_ok=True)
            with open(os.path.join(wt, where), "w") as f:
                f.write(recipe)
        return wt

    def test_choice_order(self):
        from orchestrator.core.services.vcs import build_gate as R  # подменяем там, где зовут

        cmd, origin = R.verify_cmd({}, "g/new", self._wt(self.WITH_TESTS))
        self.assertTrue(cmd.endswith("_conan.sh"))
        self.assertEqual(origin, "по умолчанию (conan)")
        self.assertEqual(
            R.verify_cmd({}, "g/new", self._wt(self.WITH_TESTS, "conanfile.py"))[1], "по умолчанию (conan)"
        )
        # рецепт без тестов и репа без conan — проверять нечем, как раньше
        self.assertEqual(R.verify_cmd({}, "g/new", self._wt("class X: pass\n")), (None, ""))
        self.assertEqual(R.verify_cmd({}, "g/new", self._wt(None)), (None, ""))
        self.assertEqual(R.verify_cmd({}, "g/new"), (None, ""))  # без рабочего дерева — дефолта нет
        self.assertFalse(R.build_configured({}, "g/new", self._wt(None)))
        self.assertTrue(R.build_configured({}, "g/new", self._wt(self.WITH_TESTS)))
        # settings.builds и свой скрипт — важнее дефолта
        self.assertEqual(
            R.verify_cmd({"builds": {"g/new": "make check"}}, "g/new", self._wt(self.WITH_TESTS)),
            ("make check", "settings.builds"),
        )
        cmd, origin = R.verify_cmd({}, "adas/software/navigation/navigation", self._wt(self.WITH_TESTS))
        self.assertEqual(origin, "config/verify")
        self.assertIn("adas__software__navigation__navigation.sh", cmd)

    def test_build_ok_runs_default(self):
        from unittest import mock

        from orchestrator.core.services.vcs import build_gate as R  # подменяем там, где зовут

        calls = []

        def fake(cmd, timeout=None, shell=None, cwd=None, **_kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        with mock.patch.object(R, "_bounded", side_effect=fake):
            self.assertTrue(R.build_ok({}, "g/new", self._wt(self.WITH_TESTS), None, require=True))
        self.assertTrue(calls and calls[0].endswith("_conan.sh"))
