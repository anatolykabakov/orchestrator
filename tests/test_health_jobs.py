"""health: последний прогон джобы error/partial — красная проверка jobs (план, архитектура f)."""

import os
import tempfile
import time
import unittest

from orchestrator.core.ledger import Ledger
from orchestrator.services.health import job_problems


class TestJobProblems(unittest.TestCase):
    def test_last_run_counts(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "ledger.sqlite3"))
        now = time.time()
        for rid, job, st, det, t in (("1", "rides", "partial", "упало элементов: 1; RuntimeError", now - 100),
                                     ("2", "precheck", "error", "timed out", now - 300),
                                     ("3", "precheck", "ok", "", now - 50),
                                     ("4", "lessons", "ok", "", now - 10)):
            led.start_run(rid, job, job, "interval", False)
            led._db.execute("UPDATE runs SET started=? WHERE run_id=?", (t, rid))
            led.finish_run(rid, st, det)
        bad = job_problems(led)
        self.assertEqual(len(bad), 1)
        self.assertTrue(bad[0].startswith("rides: partial (упало элементов: 1"))


if __name__ == "__main__":
    unittest.main()
