import os
import subprocess
import tempfile
import unittest

from orchestrator.services.repo import land_check, save_patch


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
