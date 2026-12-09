"""apply_skips: тяжёлые подмодули (update=none) и LFS (smudge --skip) в клоне демона — по настройкам проекта."""

import os
import subprocess
import tempfile
import unittest

from orchestrator.core.services.vcs.checkout import apply_skips

GITMODULES = """[submodule "depend/psd_weights"]
\tpath = depend/psd_weights
\turl = git@h:adas/psd_weights.git
[submodule "depend/psd_tidl"]
\tpath = depend/psd_tidl
\turl = git@h:adas/psd_tidl.git
"""


def cfg(repo, key):
    return subprocess.run(["git", "-C", repo, "config", "--local", "--get", key], capture_output=True, text=True).stdout.strip()


class TestApplySkips(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="skips_")
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        with open(os.path.join(self.repo, ".gitmodules"), "w") as f:
            f.write(GITMODULES)

    def test_listed_submodule_is_skipped_others_not(self):
        s = {"checkout_skip_submodules": {"adas/mw/adcu/adcu_soc_sw": ["depend/psd_weights"]}}
        apply_skips(s, "adas/mw/adcu/adcu_soc_sw", self.repo)
        self.assertEqual(cfg(self.repo, "submodule.depend/psd_weights.update"), "none")
        self.assertEqual(cfg(self.repo, "submodule.depend/psd_tidl.update"), "")

    def test_other_project_untouched(self):
        s = {"checkout_skip_submodules": {"adas/mw/adcu/adcu_soc_sw": ["depend/psd_weights"]}}
        apply_skips(s, "adas/other", self.repo)
        self.assertEqual(cfg(self.repo, "submodule.depend/psd_weights.update"), "")

    def test_lfs_skip_only_for_listed_project(self):
        apply_skips({"checkout_skip_lfs": ["adas/lmb"]}, "adas/lmb", self.repo)
        self.assertIn("--skip", cfg(self.repo, "filter.lfs.smudge"))
        other = tempfile.mkdtemp(prefix="skips_")
        subprocess.run(["git", "init", "-q", other], check=True)
        apply_skips({"checkout_skip_lfs": ["adas/lmb"]}, "adas/x", other)
        self.assertEqual(cfg(other, "filter.lfs.smudge"), "")

    def test_no_settings_noop(self):
        apply_skips({}, "adas/mw/adcu/adcu_soc_sw", self.repo)
        self.assertEqual(cfg(self.repo, "submodule.depend/psd_weights.update"), "")


if __name__ == "__main__":
    unittest.main()
