"""Реальный git во временной папке: commit_all (ревью кода H2 — в остальных тестах git подменён фейком)."""

import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.core.settings import Settings
from orchestrator.core.services.vcs import git as G
from orchestrator.core.services.fakes import FakeGitlab


def sh(cwd, *a):
    return subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True, check=True).stdout


class TestCommitAll(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        sh(self.d, "init", "-q")
        sh(self.d, "config", "user.email", "t@t")
        sh(self.d, "config", "user.name", "t")
        open(os.path.join(self.d, "a.txt"), "w").write("1\n")
        sh(self.d, "add", "a.txt")
        sh(self.d, "commit", "-qm", "first")
        self.svc = G.GitService(Settings({}), FakeGitlab([]))
        self.wt = G.Worktree(path=self.d, branch="b", repo=self.d)

    def test_commit_returns_changed_files(self):
        open(os.path.join(self.d, "a.txt"), "w").write("2\n")
        self.assertEqual(self.svc.commit_all(self.wt, "fix"), ["a.txt"])
        self.assertIn("fix", sh(self.d, "log", "-1", "--format=%s"))

    def test_nothing_staged_is_not_reported_as_previous_commit(self):
        head = sh(self.d, "rev-parse", "HEAD").strip()
        open(os.path.join(self.d, "a.txt"), "w").write("3\n")
        with mock.patch.object(G, "stage_all", lambda path: None):  # как исключённый путь/сабмодуль
            self.assertEqual(self.svc.commit_all(self.wt, "fix"), [])
        self.assertEqual(sh(self.d, "rev-parse", "HEAD").strip(), head)


class TestIsOwn(unittest.TestCase):
    """27.11 (ревью): ручной клон с локальным автором человека (.orc/ldw) не считается клоном демона."""

    def test_only_daemon_email_counts(self):
        from orchestrator.core.services.vcs import repo as RP

        human, daemon = tempfile.mkdtemp(), tempfile.mkdtemp()
        for d, email in ((human, "anatoly@mail.ru"), (daemon, "orc@atom.team")):
            sh(d, "init", "-q")
            sh(d, "config", "user.email", email)
        with mock.patch(
            "orchestrator.core.services.identity.git_author", return_value=("orchestrator", "orc@atom.team")
        ):
            self.assertFalse(RP._is_own(human))
            self.assertTrue(RP._is_own(daemon))
        self.assertFalse(os.path.exists(os.path.join(human, ".git", RP._OWN_MARK)))
        self.assertTrue(os.path.exists(os.path.join(daemon, ".git", RP._OWN_MARK)))


class TestBuildEnv(unittest.TestCase):
    def test_build_gets_no_daemon_secrets(self):
        """27.11 (ревью): сборка гоняет тесты модели — пароли демона в её окружение не попадают."""
        from orchestrator.core.services.vcs import repo as RP

        with mock.patch.dict(os.environ, {"ATOM_MM_PASSWORD": "s3cret", "ORC_PLAIN": "ok"}):
            out = RP._bounded("env", timeout=30, shell=True).stdout
        self.assertNotIn("s3cret", out)
        self.assertIn("ORC_PLAIN=ok", out)


class _Remote(unittest.TestCase):
    """bare-remote + два клона: «демон» (wt) и «коллега» (other). Ветка MR — feat от main."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.bare = os.path.join(self.root, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.bare], check=True)
        self.seed = self._clone("seed")
        self._write(self.seed, "a.cpp", "int a = 1;\n")
        self._write(self.seed, "conan.lock", json.dumps({"requires": ["x/1.0", "y/1.0"]}, indent=1) + "\n")
        sh(self.seed, "add", "-A")
        sh(self.seed, "commit", "-qm", "base")
        sh(self.seed, "push", "-q", "origin", "HEAD:main")
        sh(self.seed, "push", "-q", "origin", "HEAD:feat")
        self.wt_path = self._clone("wt")
        sh(self.wt_path, "checkout", "-q", "feat")
        self.svc = G.GitService(Settings({}), FakeGitlab([]))
        self.wt = G.Worktree(
            path=self.wt_path,
            branch="feat",
            repo=self.wt_path,
            remote_sha=sh(self.wt_path, "rev-parse", "HEAD").strip(),
        )

    def _clone(self, name):
        d = os.path.join(self.root, name)
        subprocess.run(["git", "clone", "-q", self.bare, d], check=True, capture_output=True)
        sh(d, "config", "user.email", "t@t")
        sh(d, "config", "user.name", "t")
        return d

    @staticmethod
    def _write(d, f, text):
        with open(os.path.join(d, f), "w") as fh:
            fh.write(text)

    def _commit(self, d, f, text, msg, push=None):
        self._write(d, f, text)
        sh(d, "add", "-A")
        sh(d, "commit", "-qm", msg)
        if push:
            sh(d, "push", "-q", "origin", f"HEAD:{push}")
        return sh(d, "rev-parse", "HEAD").strip()

    def _remote(self, branch):
        return sh(self.bare, "rev-parse", branch).strip()


class TestPushWithLease(_Remote):
    def test_push_fast_forward(self):
        sha = self._commit(self.wt_path, "a.cpp", "int a = 2;\n", "fix")
        self.assertTrue(self.svc.push_with_lease(self.wt, "feat"))
        self.assertEqual(self._remote("feat"), sha)

    def test_lease_protects_colleague_push(self):
        """Коллега запушил в ветку после нашего fetch — наш push (в т.ч. после rebase) не затирает его."""
        other = self._clone("other")
        theirs = self._commit(other, "b.cpp", "int b;\n", "colleague", push="feat")
        sh(self.wt_path, "fetch", "-q")  # remote-tracking свежий, но lease — на sha нашего fetch
        self._commit(self.wt_path, "a.cpp", "int a = 3;\n", "ours")
        sh(self.wt_path, "reset", "-q", "--soft", "HEAD~1")
        sh(self.wt_path, "commit", "-qm", "ours rewritten")
        self.assertFalse(self.svc.push_with_lease(self.wt, "feat"))
        self.assertEqual(self._remote("feat"), theirs)


class TestUntrackIgnored(unittest.TestCase):
    """08.12 tlr!61: «git rm --cached CMakeUserPresets.json» — кодеру git в песочнице не дают; делает оркестратор,
    только если файл закоммичен и есть в .gitignore."""

    def test_only_tracked_and_ignored_file_is_untracked(self):
        from orchestrator.agents.autofix.fix import untrack_ignored
        from orchestrator.agents.autofix.models import Verdict

        d = tempfile.mkdtemp()
        sh(d, "init", "-q")
        sh(d, "config", "user.email", "t@t")
        sh(d, "config", "user.name", "t")
        for f in ("CMakeUserPresets.json", "keep.txt"):
            open(os.path.join(d, f), "w").write("{}\n")
        sh(d, "add", "-A")
        sh(d, "commit", "-qm", "base")
        open(os.path.join(d, ".gitignore"), "w").write("CMakeUserPresets.json\n")
        ctx = mock.Mock(dry_run=False)
        v = [
            Verdict("fix", task="Убрать из индекса: `git rm --cached CMakeUserPresets.json`", n=1),
            Verdict("fix", task="git rm --cached keep.txt", n=2),
        ]
        done = untrack_ignored(ctx, d, v)
        self.assertEqual(list(done), [1])
        self.assertIn("уже сделал оркестратор", v[0].task)
        status = sh(d, "status", "--porcelain", "--", "CMakeUserPresets.json").strip()
        self.assertEqual(status, "D  CMakeUserPresets.json")
        self.assertTrue(os.path.exists(os.path.join(d, "CMakeUserPresets.json")))  # на диске остался
        self.assertEqual(sh(d, "status", "--porcelain", "--", "keep.txt").strip(), "")  # не в .gitignore — не трогаем

    def test_human_thread_command_from_why(self):
        """08.12 tlr!61: смешанный тред (git rm + решения владельца) триаж отдаёт human — git rm делаем всё равно."""
        from orchestrator.agents.autofix.fix import untrack_ignored
        from orchestrator.agents.autofix.models import Verdict

        d = tempfile.mkdtemp()
        sh(d, "init", "-q")
        sh(d, "config", "user.email", "t@t")
        sh(d, "config", "user.name", "t")
        open(os.path.join(d, "CMakeUserPresets.json"), "w").write("{}\n")
        sh(d, "add", "-A")
        sh(d, "commit", "-qm", "base")
        open(os.path.join(d, ".gitignore"), "w").write("CMakeUserPresets.json\n")
        why = "Нужны действия владельца: (1) `git rm --cached CMakeUserPresets.json`: файл в .gitignore; (2) README"
        v = [Verdict("human", why=why, n=1)]
        self.assertEqual(list(untrack_ignored(mock.Mock(dry_run=False), d, v)), [1])
        self.assertEqual(v[0].task, "")  # кодеру задания нет
        status = sh(d, "status", "--porcelain", "--", "CMakeUserPresets.json").strip()
        self.assertEqual(status, "D  CMakeUserPresets.json")


class TestMergeBuildLock(unittest.TestCase):
    """08.12 adcu!3047: после подъёма пинов lock в ветке ждёт CI conan-lock-update — сборка после слияния
    перегенерирует его только для себя и возвращает как в ветке."""

    def test_lock_regenerated_for_build_then_restored(self):
        from orchestrator.agents.ci import merge as M
        from orchestrator.core.services.vcs import build_gate as BG

        d = tempfile.mkdtemp()
        sh(d, "init", "-q")
        sh(d, "config", "user.email", "t@t")
        sh(d, "config", "user.name", "t")
        lock = os.path.join(d, "conan.lock")
        open(lock, "w").write("old\n")
        sh(d, "add", "-A")
        sh(d, "commit", "-qm", "base")
        seen = []

        def regen(project, path, log=None):
            open(lock, "w").write("new\n")
            return True

        ctx = mock.Mock(settings=Settings({}))
        with (
            mock.patch.object(BG, "lock_update", side_effect=regen),
            mock.patch.object(M, "build_ok", side_effect=lambda *a, **k: seen.append(open(lock).read()) or True),
        ):
            self.assertTrue(M._build_ok(ctx, "adas/mw/adcu/adcu_soc_sw", d))
            self.assertTrue(M._build_ok(ctx, "g/other", d))
        self.assertEqual(seen, ["new\n", "old\n"])  # adcu — со свежим lock, прочие — как есть
        self.assertEqual(open(lock).read(), "old\n")


class TestLocalLock(unittest.TestCase):
    """local_lock — одна точка lock для локальной сборки: lock_by_ci — свежий на сборку и как в HEAD после;
    прочие репы — только при правке зависимостей, и lock остаётся в правке."""

    def _repo(self):
        d = tempfile.mkdtemp()
        sh(d, "init", "-q")
        sh(d, "config", "user.email", "t@t")
        sh(d, "config", "user.name", "t")
        os.makedirs(os.path.join(d, "conan"))
        open(os.path.join(d, "conan", "conanfile.py"), "w").write("x = 1\n")
        open(os.path.join(d, "conan", "conan.lock"), "w").write("old\n")
        sh(d, "add", "-A")
        sh(d, "commit", "-qm", "base")
        return d

    def _regen(self, d):
        def regen(project, wt, log=None):
            open(os.path.join(d, "conan", "conan.lock"), "w").write("new\n")
            return True

        return regen

    def test_ci_owned_lock_fresh_for_build_then_restored(self):
        from orchestrator.core.services.vcs import build_gate as BG

        d = self._repo()
        with mock.patch.object(BG, "lock_update", side_effect=self._regen(d)):
            with BG.local_lock(Settings({}), "adas/mw/adcu/adcu_soc_sw", d) as regen:
                self.assertTrue(regen)
                self.assertEqual(open(os.path.join(d, "conan", "conan.lock")).read(), "new\n")
        self.assertEqual(open(os.path.join(d, "conan", "conan.lock")).read(), "old\n")

    def test_other_repo_only_on_dependency_change_and_keeps_lock(self):
        from orchestrator.core.services.vcs import build_gate as BG

        d = self._repo()
        with mock.patch.object(BG, "lock_update", side_effect=self._regen(d)) as lu:
            with BG.local_lock(Settings({}), "adas/replay", d) as regen:
                self.assertIsNone(regen)  # зависимости не правлены — lock не трогаем
            lu.assert_not_called()
            open(os.path.join(d, "conan", "conanfile.py"), "w").write("x = 2\n")
            with BG.local_lock(Settings({}), "adas/replay", d) as regen:
                self.assertTrue(regen)
        self.assertEqual(open(os.path.join(d, "conan", "conan.lock")).read(), "new\n")  # в правке

    def test_ci_lag_refresh_failure_builds_with_branch_lock(self):
        from orchestrator.core.services.vcs import build_gate as BG

        d = self._repo()
        with mock.patch.object(BG, "lock_update", return_value=False):
            with BG.local_lock(Settings({}), "adas/mw/adcu/adcu_soc_sw", d) as regen:
                self.assertIsNone(regen)  # освежали только отставание — не повод откатывать правку


class TestCatchUpLocks(_Remote):
    """08.12 adcu!3047: правка собралась, а push упал — CI дописал conan.lock в ветку. Только lock — правка поверх
    и push; чужой код — не трогаем."""

    def test_ci_lock_commit_rebased_and_pushed(self):
        other = self._clone("ci")
        sh(other, "checkout", "-q", "feat")
        lock = json.dumps({"requires": ["x/1.1", "y/1.0"]}, indent=1) + "\n"
        ci = self._commit(other, "conan.lock", lock, "lock", push="feat")
        self._commit(self.wt_path, "a.cpp", "int a = 5;\n", "ours")
        self.assertFalse(self.svc.push_with_lease(self.wt, "feat"))
        with mock.patch.object(G, "git_authurl", return_value=self.bare):
            self.assertTrue(self.svc.catch_up_locks(self.wt, "feat"))
        self.assertEqual(self.wt.remote_sha, ci)
        self.assertTrue(self.svc.push_with_lease(self.wt, "feat"))
        self.assertEqual(sh(self.bare, "rev-parse", "feat~1").strip(), ci)  # CI-коммит сохранён, наш — сверху

    def test_foreign_code_commit_is_not_rebased(self):
        other = self._clone("colleague")
        sh(other, "checkout", "-q", "feat")
        theirs = self._commit(other, "b.cpp", "int b;\n", "colleague", push="feat")
        self._commit(self.wt_path, "a.cpp", "int a = 6;\n", "ours")
        with mock.patch.object(G, "git_authurl", return_value=self.bare):
            self.assertFalse(self.svc.catch_up_locks(self.wt, "feat"))
        self.assertEqual(self._remote("feat"), theirs)


class TestRebaseOnto(_Remote):
    def _lock(self, x, y):
        pad = [f"p{i}/1.0" for i in range(4)]  # правки не в соседних строках — построчно сливаются
        return json.dumps({"requires": [x, *pad, y]}, indent=1) + "\n"

    def test_lockfile_adjacent_edits_reported_as_lockfile(self):
        self._commit(
            self.seed,
            "conan.lock",
            json.dumps({"requires": ["x/2.0", "y/1.0"]}, indent=1) + "\n",
            "bump x",
            push="main",
        )
        self._commit(
            self.wt_path, "conan.lock", json.dumps({"requires": ["x/1.0", "y/2.0"]}, indent=1) + "\n", "bump y"
        )
        sh(self.wt_path, "fetch", "-q", "origin", "main")
        ok, note = self.svc.rebase_onto(self.wt, sh(self.wt_path, "rev-parse", "FETCH_HEAD").strip())
        self.assertFalse(ok)
        self.assertEqual(note, "lockfile не сливается построчно (перегенерировать): conan.lock")

    def test_lockfile_conflict_merged_mechanically(self):
        self._commit(self.seed, "conan.lock", self._lock("x/1.0", "y/1.0"), "spread", push="main")
        sh(self.wt_path, "pull", "-q", "--no-rebase", "origin", "main")
        self._commit(self.seed, "conan.lock", self._lock("x/2.0", "y/1.0"), "bump x", push="main")
        self._commit(self.wt_path, "conan.lock", self._lock("x/1.0", "y/2.0"), "bump y")
        sh(self.wt_path, "fetch", "-q", "origin", "main")
        tsha = sh(self.wt_path, "rev-parse", "FETCH_HEAD").strip()
        ok, note = self.svc.rebase_onto(self.wt, tsha)
        self.assertTrue(ok, note)
        self.assertEqual(sh(self.wt_path, "status", "--porcelain").strip(), "")
        self.assertEqual(sh(self.wt_path, "merge-base", "HEAD", tsha).strip(), tsha)  # ветка поверх target
        self.assertEqual(json.load(open(os.path.join(self.wt_path, "conan.lock")))["requires"][::5], ["x/2.0", "y/2.0"])

    def test_code_conflict_aborts_clean(self):
        head = self._commit(self.wt_path, "a.cpp", "int a = 10;\n", "ours")
        self._commit(self.seed, "a.cpp", "int a = 20;\n", "theirs", push="main")
        sh(self.wt_path, "fetch", "-q", "origin", "main")
        ok, note = self.svc.rebase_onto(self.wt, sh(self.wt_path, "rev-parse", "FETCH_HEAD").strip())
        self.assertFalse(ok)
        self.assertIn("a.cpp", note)
        self.assertEqual(sh(self.wt_path, "rev-parse", "HEAD").strip(), head)  # rebase --abort: всё как было
        self.assertEqual(sh(self.wt_path, "status", "--porcelain").strip(), "")


class TestMerge(_Remote):
    def test_code_conflict_listed_then_finish(self):
        self._commit(self.wt_path, "a.cpp", "int a = 10;\n", "ours")
        self._commit(self.seed, "a.cpp", "int a = 20;\n", "theirs", push="main")
        sh(self.wt_path, "fetch", "-q", "origin", "main")
        ok, code, deleted, locks, note = self.svc.merge_start(
            self.wt, sh(self.wt_path, "rev-parse", "FETCH_HEAD").strip()
        )
        self.assertTrue(ok, note)
        self.assertEqual((code, deleted, locks), (["a.cpp"], [], []))
        self.assertEqual(self.svc.conflict_markers(self.wt, code), ["a.cpp"])
        self._write(self.wt_path, "a.cpp", "int a = 30;\n")  # «модель разрешила»
        self.assertEqual(self.svc.conflict_markers(self.wt, code), [])
        self.assertTrue(self.svc.merge_finish(self.wt, "merge main"))
        self.assertEqual(len(sh(self.wt_path, "log", "-1", "--format=%P").split()), 2)  # merge-коммит

    def test_abort_restores_branch(self):
        head = self._commit(self.wt_path, "a.cpp", "int a = 10;\n", "ours")
        self._commit(self.seed, "a.cpp", "int a = 20;\n", "theirs", push="main")
        sh(self.wt_path, "fetch", "-q", "origin", "main")
        self.svc.merge_start(self.wt, sh(self.wt_path, "rev-parse", "FETCH_HEAD").strip())
        self.svc.merge_abort(self.wt)
        self.assertEqual(sh(self.wt_path, "rev-parse", "HEAD").strip(), head)
        self.assertEqual(sh(self.wt_path, "status", "--porcelain").strip(), "")


if __name__ == "__main__":
    unittest.main()


class TestRebaseBeforeFix(_Remote):
    """gitlab_comments: ветка MR — на свежий target до правки (как autofix orchestra); конфликт — правим как есть."""

    def _rebase(self):
        from orchestrator.agents.autofix.one import _rebase

        ctx = SimpleNamespace(settings=Settings({}), services=SimpleNamespace(git=self.svc), log=mock.Mock())
        with mock.patch.object(G, "git_authurl", return_value=self.bare):
            return _rebase(ctx, {"id": "g/p!1", "project": "g/p", "target": "main"}, self.wt)

    def test_behind_branch_is_rebased(self):
        self._commit(self.wt_path, "a.cpp", "int a = 2;\n", "ours")
        tsha = self._commit(self.seed, "b.cpp", "int b;\n", "theirs", push="main")
        self.assertIn("коммит(ов) на", self._rebase())
        self.assertEqual(sh(self.wt_path, "merge-base", "HEAD", tsha).strip(), tsha)

    def test_rebased_commits_are_ours_after_push(self):
        """После rebase у коммитов MR новые sha — push запоминает все, иначе foreign_recent счёл бы их чужими."""
        from orchestrator.agents.autofix.one import _rebased
        from orchestrator.agents.shared.land import _new_commits

        self.wt.remote_sha = self._commit(self.wt_path, "a.cpp", "int a = 2;\n", "ours")
        self._commit(self.seed, "b.cpp", "int b;\n", "theirs", push="main")
        self.assertTrue(_rebased(self._rebase()))
        head = sh(self.wt_path, "rev-parse", "HEAD").strip()
        self.assertNotEqual(head, self.wt.remote_sha)
        self.assertIn(head, _new_commits(self.wt))

    def test_conflict_keeps_branch_as_is(self):
        head = self._commit(self.wt_path, "a.cpp", "int a = 10;\n", "ours")
        self._commit(self.seed, "a.cpp", "int a = 20;\n", "theirs", push="main")
        self.assertTrue(self._rebase().startswith("без rebase: конфликт не в lockfile: a.cpp"))
        self.assertEqual(sh(self.wt_path, "rev-parse", "HEAD").strip(), head)

    def test_up_to_date_branch_untouched(self):
        sh(self.wt_path, "pull", "-q", "--no-rebase", "origin", "main")
        head = self._commit(self.wt_path, "a.cpp", "int a = 2;\n", "ours")
        self.assertEqual(self._rebase(), "")
        self.assertEqual(sh(self.wt_path, "rev-parse", "HEAD").strip(), head)
