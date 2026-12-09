"""checkout_path: репы — в workspace под своим именем; явный путь из checkouts; коллизия имён."""

import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.core.services.vcs.repo import checkout_path


def repo(path, origin):
    os.makedirs(path)
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(["git", "-C", path, "remote", "add", "origin", origin], check=True)


class TestCheckoutPath(unittest.TestCase):
    def setUp(self):
        self.ws = tempfile.mkdtemp(prefix="ws_")
        self.s = {"workspace": self.ws}

    def test_existing_repo_by_name(self):
        repo(os.path.join(self.ws, "navigation"), "git@h:adas/software/navigation/navigation.git")
        self.assertEqual(
            checkout_path(self.s, "adas/software/navigation/navigation"),
            os.path.join(os.path.realpath(self.ws), "navigation"),
        )

    def test_missing_repo_goes_to_workspace(self):
        self.assertEqual(
            checkout_path(self.s, "adas/software/appware"), os.path.join(os.path.realpath(self.ws), "appware")
        )

    def test_name_taken_by_other_repo(self):
        repo(os.path.join(self.ws, "utils"), "git@h:other/utils.git")
        self.assertEqual(
            checkout_path(self.s, "adas/mw/utils"), os.path.join(os.path.realpath(self.ws), "adas__mw__utils")
        )

    def test_explicit_checkout_wins(self):
        s = {"workspace": self.ws, "checkouts": {"g/x": "/somewhere/x"}}
        self.assertEqual(checkout_path(s, "g/x"), "/somewhere/x")


class TestGitNet(unittest.TestCase):
    """Сетевая ошибка через прокси → повтор напрямую; отказ по существу (lease) — без повтора."""

    def _run(self, *results):
        from unittest import mock
        from orchestrator.core.services.vcs import net as R  # git_net зовёт _run своего модуля

        calls = []

        def fake(args, **_):
            calls.append(args)
            rc, err = results[len(calls) - 1]
            return subprocess.CompletedProcess(args, rc, "", err)

        with mock.patch.object(R, "_run", side_effect=fake):
            r = R.git_net(["git", "-C", "/w", "push", "https://oauth2:tok@gl.example/g/p.git", "HEAD:b"])
        return r, calls

    def test_proxy_error_retries_direct(self):
        r, calls = self._run(
            (
                128,
                "fatal: unable to access 'https://gl.example/g/p.git/': Unable to receive " "initial SOCKS5 response.",
            ),
            (0, ""),
        )
        self.assertEqual(r.returncode, 0)
        self.assertEqual(calls[1][:5], ["git", "-c", "http.https://gl.example/.proxy=", "-c", "http.proxy="])

    def test_lease_rejection_not_retried(self):
        r, calls = self._run((1, "! [rejected] HEAD -> b (stale info)"))
        self.assertEqual((r.returncode, len(calls)), (1, 1))


class TestStageAll(unittest.TestCase):
    """Общий workspace: чужое неотслеживаемое (каталоги, вложенные репы) не попадает в наш коммит."""

    def test_foreign_untracked_not_committed_new_file_is(self):
        from orchestrator.core.services.vcs.repo import remember_foreign, stage_all

        d = tempfile.mkdtemp(prefix="stage_")
        g = lambda *a: subprocess.run(
            ["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", *a],
            check=True,
            capture_output=True,
            text=True,
        )
        g("init", "-q")
        open(os.path.join(d, "conanfile.py"), "w").write("a")
        g("add", "-A")
        g("commit", "-qm", "init")
        os.makedirs(os.path.join(d, "app", "dms"))
        open(os.path.join(d, "app", "dms", "x.cpp"), "w").write("чужое")
        nested = os.path.join(d, ".claude", "worktrees", "wt")
        os.makedirs(nested)
        subprocess.run(["git", "init", "-q", nested], check=True)
        remember_foreign(d)
        open(os.path.join(d, "conanfile.py"), "w").write("b")
        open(os.path.join(d, "new_test.cpp"), "w").write("моё")
        stage_all(d)
        staged = g("diff", "--cached", "--name-only").stdout.split()
        self.assertEqual(sorted(staged), ["conanfile.py", "new_test.cpp"])


class TestIsolatedCheckout(unittest.TestCase):
    """Демон работает в своём клоне <ws>/.orc/<имя>: ручной чекаут не переключается, его неотслеживаемое
    не попадает к демону; игнорируемые каталоги из checkout_links — ссылками."""

    def test_daemon_clone_leaves_manual_checkout_alone(self):
        from orchestrator.core.services.vcs.repo import daemon_path, ensure_repo

        ws = tempfile.mkdtemp(prefix="iso_")
        g = lambda d, *a: subprocess.run(
            ["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", *a],
            check=True,
            capture_output=True,
            text=True,
        )
        origin = os.path.join(ws, "origin.git")
        subprocess.run(["git", "init", "-q", "--bare", origin], check=True)
        user = os.path.join(ws, "proj")
        subprocess.run(["git", "clone", "-q", origin, user], check=True, capture_output=True)
        open(os.path.join(user, ".gitignore"), "w").write("depend/**\n")
        open(os.path.join(user, "a.txt"), "w").write("1")
        g(user, "add", "-A")
        g(user, "commit", "-qm", "init")
        g(user, "push", "-q", "origin", "HEAD:master")
        g(user, "checkout", "-qb", "feature")
        open(os.path.join(user, "a.txt"), "w").write("2")
        g(user, "commit", "-qam", "f")
        g(user, "push", "-q", "origin", "feature")
        g(user, "checkout", "-q", "master")
        os.makedirs(os.path.join(user, "depend", "sdk"))
        os.makedirs(os.path.join(user, "mine"))
        open(os.path.join(user, "mine", "x"), "w").write("ручное")
        gl = SimpleNamespace(live=True, host=lambda: "gl.invalid", token=lambda: "tok")  # боевой GitLab — флаг live
        st = {"workspace": ws, "checkouts": {"g/proj": user}, "checkout_links": {"g/proj": ["depend/*"]}}
        wt = ensure_repo(st, gl, "g/proj", "feature")
        self.assertEqual(wt, daemon_path(st, "g/proj"))
        self.assertEqual(wt, os.path.join(ws, ".orc", "proj"))
        self.assertEqual(open(os.path.join(wt, "a.txt")).read(), "2")
        self.assertTrue(os.path.islink(os.path.join(wt, "depend", "sdk")))
        self.assertFalse(os.path.exists(os.path.join(wt, "mine")))
        self.assertEqual(g(user, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(), "master")  # не тронут
        self.assertEqual(open(os.path.join(user, "a.txt")).read(), "1")
        open(os.path.join(wt, "junk"), "w").write("остаток прошлого хода")
        ensure_repo(st, gl, "g/proj", "master")  # повторно: свой клон чистится
        self.assertFalse(os.path.exists(os.path.join(wt, "junk")))
        self.assertTrue(os.path.islink(os.path.join(wt, "depend", "sdk")))


class TestResetSubmodules(unittest.TestCase):
    """Откат рабочего дерева ставит подмодули на коммиты HEAD и снимает их правки (adcu !2875 → !2819)."""

    def test_dirty_submodule_on_wrong_commit_is_reset(self):
        import subprocess, tempfile, os
        from orchestrator.core.services.vcs.repo import reset_submodules

        def g(*a, cwd):
            return subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                cwd=cwd,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        root = tempfile.mkdtemp(prefix="sub_")
        sub, sup = os.path.join(root, "sub"), os.path.join(root, "sup")
        os.makedirs(sub)
        g("init", "-q", cwd=sub)
        open(os.path.join(sub, "cfg"), "w").write("v1\n")
        g("add", ".", cwd=sub)
        g("commit", "-qm", "v1", cwd=sub)
        c1 = g("rev-parse", "HEAD", cwd=sub)
        open(os.path.join(sub, "cfg"), "w").write("v2\n")
        g("commit", "-qam", "v2", cwd=sub)
        os.makedirs(sup)
        g("init", "-q", cwd=sup)
        g("submodule", "-q", "add", sub, "dep", cwd=sup)
        g("-C", "dep", "checkout", "-q", c1, cwd=sup)
        g("commit", "-qam", "pin v1", cwd=sup)
        dep = os.path.join(sup, "dep")
        g("checkout", "-q", "master" if "master" in g("branch", cwd=dep) else "main", cwd=dep)  # чужой коммит
        open(os.path.join(dep, "cfg"), "a").write("правка кодера\n")  # и правка
        os.environ["GIT_CONFIG_PARAMETERS"] = "'protocol.file.allow=always'"
        try:
            reset_submodules(sup)
        finally:
            os.environ.pop("GIT_CONFIG_PARAMETERS", None)
        self.assertEqual(g("rev-parse", "HEAD", cwd=dep), c1)
        self.assertEqual(open(os.path.join(dep, "cfg")).read(), "v1\n")


class TestStageAllSkipsSubmodules(unittest.TestCase):
    def test_moved_submodule_pin_is_not_staged(self):
        import subprocess, tempfile, os
        from orchestrator.core.services.vcs.repo import stage_all

        def g(*a, cwd):
            return subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                cwd=cwd,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        root = tempfile.mkdtemp(prefix="stg_")
        sub, sup = os.path.join(root, "sub"), os.path.join(root, "sup")
        os.makedirs(sub)
        g("init", "-q", cwd=sub)
        for v in ("v1", "v2"):
            open(os.path.join(sub, "f"), "w").write(v)
            g("add", ".", cwd=sub)
            g("commit", "-qm", v, cwd=sub)
        os.makedirs(sup)
        g("init", "-q", cwd=sup)
        g("submodule", "-q", "add", sub, "dep", cwd=sup)
        g("commit", "-qm", "pin", cwd=sup)
        g("checkout", "-q", "HEAD~1", cwd=os.path.join(sup, "dep"))  # подмодуль уехал
        open(os.path.join(sup, "code.cpp"), "w").write("fix\n")  # правка кодера
        stage_all(sup)
        staged = g("diff", "--cached", "--name-only", cwd=sup).split()
        self.assertEqual(staged, ["code.cpp"])


class TestTouchedLocks(unittest.TestCase):
    def test_lock_edit_detected(self):
        import subprocess, tempfile, os
        from orchestrator.core.services.vcs.repo import touched_locks

        d = tempfile.mkdtemp(prefix="lk_")
        g = lambda *a: subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=d, check=True, capture_output=True
        )
        g("init", "-q")
        os.makedirs(os.path.join(d, "conan"))
        for f in ("conan/conan.lock", "a.cpp"):
            open(os.path.join(d, f), "w").write("x\n")
        g("add", ".")
        g("commit", "-qm", "i")
        open(os.path.join(d, "a.cpp"), "w").write("y\n")
        self.assertEqual(touched_locks(d), [])
        open(os.path.join(d, "conan/conan.lock"), "w").write("y\n")
        self.assertEqual(touched_locks(d), ["conan/conan.lock"])
