"""heavy.slot: одна тяжёлая работа на машину — второй берущий без ожидания получает False."""

import os
import tempfile
import unittest
from unittest import mock

from orchestrator.core.services.vcs import heavy


class TestHeavySlot(unittest.TestCase):
    def test_second_holder_without_wait_is_refused(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "LOCK", os.path.join(d, "heavy.lock")):
            with heavy.slot("сборка") as got:
                self.assertTrue(got)
                self.assertIn("сборка", heavy.holder())
                with heavy.slot("replay", wait=False) as second:
                    self.assertFalse(second)
            with heavy.slot("replay", wait=False) as again:
                self.assertTrue(again)

    def test_wrap_prefixes_flock(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(heavy, "LOCK", os.path.join(d, "h.lock")):
            self.assertEqual(heavy.wrap(["bash", "x.sh"])[:2], ["flock", os.path.join(d, "h.lock")])


if __name__ == "__main__":
    unittest.main()
