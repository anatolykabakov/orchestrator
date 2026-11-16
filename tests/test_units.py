"""units: одно состояние единицы работы для всех читателей (orc_status, дайджест, close_plan)."""

import json
import os
import tempfile
import unittest

from orchestrator.core.ledger import Ledger
from orchestrator.services import units


class TestUnits(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))

    def put(self, key, val):
        self.led.set_state(key, json.dumps(val))

    def test_code_task_close_by_mrs(self):
        self.put("task.ADAS-1.plan", {"type": "code", "steps": [{"repo": "a/lmb"}, {"repo": "a/spec"}]})
        self.put("ticket_mrs.ADAS-1", {"mrs": [{"project": "a/lmb", "state": "merged"}, {"project": "a/spec", "state": "opened"}]})
        u = units.load(self.led, "ADAS-1")
        self.assertEqual((u["expected_repos"], u["merged_repos"]), (["a/lmb", "a/spec"], ["a/lmb"]))
        self.assertFalse(units.can_close_by_mrs(u))  # один ещё открыт
        self.assertEqual(units.pipeline(u), "MR смержено 1 из 2")
        self.put("ticket_mrs.ADAS-1", {"mrs": [{"project": "a/lmb", "state": "merged"}, {"project": "a/spec", "state": "merged"}]})
        self.assertTrue(units.can_close_by_mrs(units.load(self.led, "ADAS-1")))

    def test_analysis_closes_by_conclusions_not_mrs(self):
        """ADAS-54609: задача на анализ с влитым MR — не «в Done», пока нет выводов."""
        self.put("ticket_mrs.ADAS-2", {"mrs": [{"project": "a/x", "state": "merged"}]})
        self.put("analysis_review.ADAS-2", {"complete": False, "missing": [{"missing": "нет сравнения"}]})
        u = units.load(self.led, "ADAS-2")
        self.assertTrue(u["is_analysis"] and units.analysis_open(u))
        self.assertFalse(units.can_close_by_mrs(u))
        self.assertEqual(u["expected_repos"], [])
        self.put("analysis_review.ADAS-2", {"complete": True})
        self.assertTrue(units.can_close_by_mrs(units.load(self.led, "ADAS-2")))

    def test_mr_unit(self):
        u = units.load(self.led, "mr:g/p!3")
        self.assertEqual((u["ticket"], u["plan"], u["session"]), ("", {}, ""))


if __name__ == "__main__":
    unittest.main()
