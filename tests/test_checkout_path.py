"""checkout_path: репы — в workspace под своим именем; явный путь из checkouts; коллизия имён."""

import os
import subprocess
import tempfile
import unittest

from orchestrator.services.repo import checkout_path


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


if __name__ == "__main__":
    unittest.main()
