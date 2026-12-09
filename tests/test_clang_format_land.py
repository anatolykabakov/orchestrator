"""Посадка правки: clang-format пиненной версии по изменённым C++ файлам (adas/replay!67 — красный lint)."""

import os
import subprocess
import tempfile
import unittest

from orchestrator.core.services.vcs import clang_format as CF


def sh(cwd, *a):
    subprocess.run(["git", "-C", cwd, *a], check=True, capture_output=True)


class TestFormatChanged(unittest.TestCase):
    def _repo(self, pin: str):
        d = tempfile.mkdtemp()
        sh(d, "init", "-q")
        sh(d, "config", "user.email", "t@t")
        sh(d, "config", "user.name", "t")
        cfg = (
            (
                "repos:\n  - repo: https://github.com/pre-commit/mirrors-clang-format\n"
                f"    rev: v{pin}\n    hooks:\n      - id: clang-format\n"
            )
            if pin
            else "repos: []\n"
        )
        open(os.path.join(d, ".pre-commit-config.yaml"), "w").write(cfg)
        open(os.path.join(d, ".clang-format"), "w").write("BasedOnStyle: Google\n")
        open(os.path.join(d, "a.cpp"), "w").write("int main(){return 0;}\n")
        sh(d, "add", "-A")
        sh(d, "commit", "-qm", "base")
        open(os.path.join(d, "a.cpp"), "w").write("int   f( int x ){return x;}\n")
        return d

    def test_pinned_version_formats_changed_files(self):
        if not CF.binary("20.1.3"):
            self.skipTest("нет clang-format 20.1.3")
        d = self._repo("20.1.3")
        self.assertEqual(CF.format_changed(d), ["a.cpp"])
        self.assertIn("int f(int x)", open(os.path.join(d, "a.cpp")).read())

    def test_local_hook_uses_system_clang_format(self):
        """adas/replay: локальный хук `entry: clang-format` — CI берёт системный, и мы тоже (порядок include)."""
        import shutil

        if not shutil.which("clang-format"):
            self.skipTest("нет системного clang-format")
        d = self._repo("")
        open(os.path.join(d, ".pre-commit-config.yaml"), "w").write(
            "repos:\n  - repo: local\n    hooks:\n      - id: clang-format\n        name: clang-format\n"
            "        entry: clang-format\n        args: [-i]\n        language: python\n        types: [c++]\n"
        )
        open(os.path.join(d, "a.cpp"), "w").write("#include <b.h>\n#include <a.h>\nint main(){return 0;}\n")
        self.assertEqual(CF.format_changed(d), ["a.cpp"])
        self.assertTrue(open(os.path.join(d, "a.cpp")).read().startswith("#include <a.h>\n#include <b.h>"))

    def test_no_pin_no_touch(self):
        d = self._repo("")
        self.assertEqual(CF.format_changed(d), [])
        self.assertIn("int   f( int x )", open(os.path.join(d, "a.cpp")).read())


if __name__ == "__main__":
    unittest.main()
