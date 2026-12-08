"""mr-review: отпечаток изменений автора — ребейз и бамп пина не повод для нового ревью моделью."""

import os
import subprocess
import tempfile
import unittest

from orchestrator.agents.care.mr.review import diff as D


def _git(cwd, *a):
    r = subprocess.run(["git", "-C", cwd, *a], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _write(cwd, name, text):
    os.makedirs(os.path.dirname(os.path.join(cwd, name)) or cwd, exist_ok=True)
    with open(os.path.join(cwd, name), "w") as f:
        f.write(text)


class TestFingerprint(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.origin = os.path.join(tmp, "origin")
        os.makedirs(self.origin)
        _git(self.origin, "init", "-q", "-b", "master")
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            _git(self.origin, "config", k, v)
        _write(self.origin, "src/a.cpp", "int a = 1;\n")
        _write(self.origin, "conan/conanfile.py", 'self.requires("appware/2.7.0@atom/stable")\n')
        _write(self.origin, "conan/conan.lock", "{}\n")
        _git(self.origin, "add", "-A")
        _git(self.origin, "commit", "-qm", "base")
        _git(self.origin, "checkout", "-qb", "feat")
        _write(self.origin, "src/b.cpp", "int b = 2;\n")
        _git(self.origin, "add", "-A")
        _git(self.origin, "commit", "-qm", "feature")
        self.wt = os.path.join(tmp, "wt")
        subprocess.run(["git", "clone", "-q", "-b", "feat", self.origin, self.wt], check=True)
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            _git(self.wt, "config", k, v)

    def fp(self):
        _git(self.wt, "fetch", "-q", "origin")
        return D.fingerprint(self.wt, "master")

    def test_rebase_and_pin_bump_keep_it_code_change_moves_it(self):
        before = self.fp()
        # master ушёл вперёд — ребейз ветки
        _git(self.origin, "checkout", "-q", "master")
        _write(self.origin, "src/a.cpp", "int a = 10;\n")
        _git(self.origin, "commit", "-qam", "master moves")
        _git(self.wt, "fetch", "-q", "origin")
        _git(self.wt, "rebase", "-q", "origin/master")
        self.assertEqual(self.fp(), before)
        # бамп пина и перегенерация lock
        _write(self.wt, "conan/conanfile.py", 'self.requires("appware/2.8.0-dev.39+gfea8d9ce@atom/mr-375")\n')
        _write(self.wt, "conan/conan.lock", '{"requires": ["appware/2.8.0"]}\n')
        _git(self.wt, "commit", "-qam", "Bump appware")
        self.assertEqual(self.fp(), before)
        # правка кода автора
        _write(self.wt, "src/b.cpp", "int b = 3;\n")
        _git(self.wt, "commit", "-qam", "fix")
        self.assertNotEqual(self.fp(), before)


if __name__ == "__main__":
    unittest.main()
