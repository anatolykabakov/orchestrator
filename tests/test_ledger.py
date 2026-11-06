import unittest

from orchestrator_mvp.core import Ledger


class TestLedger(unittest.TestCase):
    def setUp(self):
        self.ticks = iter(range(1, 1000))
        self.led = Ledger(":memory:", clock=lambda: next(self.ticks))

    def test_done_mark_idempotency(self):
        self.assertFalse(self.led.done("review", "mr!1"))
        self.led.mark("review", "mr!1")
        self.assertTrue(self.led.done("review", "mr!1"))
        self.assertFalse(self.led.done("review", "mr!2"))

    def test_runs_lifecycle(self):
        self.led.start_run("r1", "mr-review", "mr_review", "manual", dry_run=True)
        self.led.finish_run("r1", "ok")
        runs = self.led.recent_runs()
        self.assertEqual(runs[0]["run_id"], "r1")
        self.assertEqual(runs[0]["status"], "ok")
        self.assertEqual(runs[0]["dry_run"], 1)

    def test_audit_append(self):
        self.led.audit("review.comment", "mr!1", "ok", "note", run_id="r1")
        self.led.audit("review.comment", "mr!2", "dry", "note2", run_id="r1")
        aud = self.led.recent_audit()
        self.assertEqual(len(aud), 2)
        self.assertEqual(aud[0]["target"], "mr!2")  # DESC по времени

    def test_state_kv(self):
        self.assertEqual(self.led.get_state("wm", "none"), "none")
        self.led.set_state("wm", "123")
        self.assertEqual(self.led.get_state("wm"), "123")


if __name__ == "__main__":
    unittest.main()
