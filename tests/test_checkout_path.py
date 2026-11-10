"""checkout_path: репы — в workspace под своим именем; явный путь из checkouts; коллизия имён."""

import os
import subprocess
import tempfile
import unittest

from orchestrator.services.repo import _dirty_elsewhere, checkout_path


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
        self.assertEqual(checkout_path(self.s, "adas/software/navigation/navigation"),
                         os.path.join(os.path.realpath(self.ws), "navigation"))

    def test_missing_repo_goes_to_workspace(self):
        self.assertEqual(checkout_path(self.s, "adas/software/appware"),
                         os.path.join(os.path.realpath(self.ws), "appware"))

    def test_name_taken_by_other_repo(self):
        repo(os.path.join(self.ws, "utils"), "git@h:other/utils.git")
        self.assertEqual(checkout_path(self.s, "adas/mw/utils"),
                         os.path.join(os.path.realpath(self.ws), "adas__mw__utils"))

    def test_explicit_checkout_wins(self):
        s = {"workspace": self.ws, "checkouts": {"g/x": "/somewhere/x"}}
        self.assertEqual(checkout_path(s, "g/x"), "/somewhere/x")


class TestDirtyElsewhere(unittest.TestCase):
    """Общий workspace: ручные правки на другой ветке не сносим; сдвиг указателя сабмодуля — не правка."""

    def setUp(self):
        d = tempfile.mkdtemp(prefix="dirty_")
        g = lambda *a, cwd: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                                            "-c", "protocol.file.allow=always", *a], cwd=cwd, check=True,
                                           capture_output=True)
        self.g = g
        self.sub, self.top = os.path.join(d, "sub"), os.path.join(d, "top")
        for p in (self.sub, self.top):
            os.makedirs(p)
            g("init", "-q", "-b", "master", cwd=p)
        open(os.path.join(self.sub, "a"), "w").write("1")
        g("add", "a", cwd=self.sub); g("commit", "-qm", "s1", cwd=self.sub)
        open(os.path.join(self.top, "f"), "w").write("1")
        g("add", "f", cwd=self.top)
        g("submodule", "add", "-q", self.sub, "m", cwd=self.top)
        g("commit", "-qm", "t1", cwd=self.top)
        g("checkout", "-qb", "manual", cwd=self.top)
        self.m = os.path.join(self.top, "m")

    def test_clean(self):
        self.assertEqual(_dirty_elsewhere(self.top, "mr"), "")

    def test_submodule_pointer_moved_is_not_dirty(self):
        open(os.path.join(self.m, "a"), "w").write("2")
        self.g("commit", "-qam", "s2", cwd=self.m)
        open(os.path.join(self.top, "untracked"), "w").write("x")
        self.assertEqual(_dirty_elsewhere(self.top, "mr"), "")

    def test_edit_inside_submodule_is_dirty(self):
        open(os.path.join(self.m, "a"), "w").write("3")
        self.assertEqual(_dirty_elsewhere(self.top, "mr"), "manual")

    def test_tracked_edit_is_dirty_but_not_on_same_branch(self):
        open(os.path.join(self.top, "f"), "w").write("2")
        self.assertEqual(_dirty_elsewhere(self.top, "mr"), "manual")
        self.assertEqual(_dirty_elsewhere(self.top, "manual"), "")


if __name__ == "__main__":
    unittest.main()


class TestGitNet(unittest.TestCase):
    """Сетевая ошибка через прокси → повтор напрямую; отказ по существу (lease) — без повтора."""

    def _run(self, *results):
        from unittest import mock
        from orchestrator.services import repo as R
        calls = []

        def fake(args, **_):
            calls.append(args)
            rc, err = results[len(calls) - 1]
            return subprocess.CompletedProcess(args, rc, "", err)
        with mock.patch.object(R, "_run", side_effect=fake):
            r = R.git_net(["git", "-C", "/w", "push", "https://oauth2:tok@gl.example/g/p.git", "HEAD:b"])
        return r, calls

    def test_proxy_error_retries_direct(self):
        r, calls = self._run((128, "fatal: unable to access 'https://gl.example/g/p.git/': Unable to receive "
                                    "initial SOCKS5 response."), (0, ""))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(calls[1][:5], ["git", "-c", "http.https://gl.example/.proxy=", "-c", "http.proxy="])

    def test_lease_rejection_not_retried(self):
        r, calls = self._run((1, "! [rejected] HEAD -> b (stale info)"))
        self.assertEqual((r.returncode, len(calls)), (1, 1))


class TestStageAll(unittest.TestCase):
    """Общий workspace: чужое неотслеживаемое (каталоги, вложенные репы) не попадает в наш коммит."""

    def test_foreign_untracked_not_committed_new_file_is(self):
        from orchestrator.services.repo import remember_foreign, stage_all
        d = tempfile.mkdtemp(prefix="stage_")
        g = lambda *a: subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                      check=True, capture_output=True, text=True)
        g("init", "-q")
        open(os.path.join(d, "conanfile.py"), "w").write("a")
        g("add", "-A"); g("commit", "-qm", "init")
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

