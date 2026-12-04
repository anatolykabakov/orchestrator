"""27.11 lmb!195: fix-pipeline выключил флаг, ради которого был MR, и сказал только в CHANGELOG; Даниилу никто не ответил,
что корпус красный. Проверка отката своего MR, сообщение коммита, итог CI — просившему."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.care.mr import pipeline as P
from orchestrator.agents.inbox import act
from orchestrator.core.context import Logger
from orchestrator.core.ledger import Ledger

MR_DIFF = """--- a/config/lmb.json
+++ b/config/lmb.json
@@
-  "lane_span_extension_factor": 0.1,
+  "lane_span_extension_factor": 0.1,
+  "cap_span_to_observation": true,
+  "cap_span_floor_margin_m": 2.0,
"""
FIX_DIFF = """--- a/config/lmb.json
+++ b/config/lmb.json
@@
-  "cap_span_to_observation": true,
+  "cap_span_to_observation": false,
"""


class TestRevertOwn(unittest.TestCase):
    def test_fix_undoing_mr_lines_is_caught(self):
        self.assertEqual(P.reverted_own(MR_DIFF, FIX_DIFF), ['"cap_span_to_observation": true,'])

    def test_unrelated_fix_passes(self):
        fix = "--- a/x.cpp\n+++ b/x.cpp\n-  return a+b;\n+  return a + b;\n"
        self.assertEqual(P.reverted_own(MR_DIFF, fix), [])


class TestFixMsg(unittest.TestCase):
    def test_no_cut_mid_word_and_full_cause_in_body(self):
        cause = "включение cap_span_to_observation: true в config/lmb.json при незакрытом пункте корпуса ломает dataset_check"
        msg = P._fix_msg(f"cause: {cause}")
        head, _, body = msg.partition("\n\n")
        self.assertLessEqual(len(head), 72)
        self.assertTrue(head.endswith("…"))
        self.assertNotIn("незакр…", head)
        self.assertEqual(body, cause)
        self.assertEqual(P._fix_msg("cause: короткая причина"), "fix: короткая причина")


class TestCiFollowup(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.said = []
        self.ci = {"status": "failed", "failed": ["dataset_check", "cpp_test"]}
        gl = SimpleNamespace(ci=lambda mr_id: self.ci, jobs=lambda mr_id: [])
        self.ctx = SimpleNamespace(
            ledger=self.led, dry_run=False, services=SimpleNamespace(gitlab=gl), log=Logger(quiet=True)
        )
        self.mr = {"id": "g/lmb!195", "sha": "f709e75b8eb7", "web_url": "https://g/lmb/-/merge_requests/195"}
        act.remember_ci(self.ctx, self.mr, "f709e75b8eb7", {"mm": {"post_id": "p1"}})
        self.ev = {"payload": {"mr": self.mr}}

    def run_ev(self):
        orig = act._say
        act._say = lambda ctx, to, text: self.said.append(text)
        try:
            return act._ci_followup(self.ctx, self.ev)
        finally:
            act._say = orig

    def test_red_told_once_then_green_clears(self):
        self.run_ev()
        self.run_ev()  # тот же красный коммит — второй раз не пишем
        self.assertEqual(len(self.said), 1)
        self.assertIn("dataset_check, cpp_test", self.said[0])
        self.ci = {"status": "success", "failed": []}
        self.run_ev()
        self.assertIn("зелёный", self.said[-1])
        self.assertIsNone(self.led.get_json(act.CI_FOLLOW + "g/lmb!195", None))

    def test_running_is_silent(self):
        self.ci = {"status": "running", "failed": []}
        self.run_ev()
        self.assertEqual(self.said, [])


if __name__ == "__main__":
    unittest.main()
