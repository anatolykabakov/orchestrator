import unittest

from orchestrator.core import Context, Ledger, Logger
from orchestrator.core.agent import FunctionAgent
from orchestrator.core.errors import SkipItem
from orchestrator.core.runtime import Runner


class TestRunner(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(":memory:")
        self.runner = Runner(
            lambda run_id, dry: Context(
                settings=None,
                services=None,
                ledger=self.led,
                log=Logger(quiet=True),
                dry_run=dry,
                run_id=run_id,
            ),
            self.led,
        )

    def test_failed_items_make_run_partial_with_traceback(self):
        from orchestrator.core.agent import ForEach

        def one(c, v):
            if v == 2:
                raise ValueError("boom on 2")
            return v

        a = ForEach(FunctionAgent(one, name="one"), on_error="collect")
        out = self.runner.run(a, value=[1, 2, 3], dry_run=True)
        self.assertEqual(out.status, "partial")
        self.assertEqual(out.value, [1, 3])
        rows = self.led._q("SELECT detail FROM audit WHERE action='foreach.error'")
        self.assertIn("ValueError: boom on 2", rows[0]["detail"])
        self.assertIn("Traceback", rows[0]["detail"])

    def test_ok(self):
        a = FunctionAgent(lambda c, v: "done", name="a")
        out = self.runner.run(a, dry_run=True)
        self.assertEqual(out.status, "ok")
        self.assertEqual(out.value, "done")

    def test_skipitem_is_skipped_not_error(self):
        a = FunctionAgent(lambda c, v: (_ for _ in ()).throw(SkipItem("nothing")), name="a")
        out = self.runner.run(a)
        self.assertEqual(out.status, "skipped")

    def test_bare_exception_is_loud_error(self):
        a = FunctionAgent(lambda c, v: (_ for _ in ()).throw(ValueError("bug")), name="a")
        out = self.runner.run(a)
        self.assertEqual(out.status, "error")
        self.assertIn("ValueError", out.detail)

    def test_ctrl_c_marks_interrupted(self):
        """27.11 (ревью): Ctrl-C ручного прогона — interrupted, а не вечный running (повторный запуск при старте)."""
        a = FunctionAgent(lambda c, v: (_ for _ in ()).throw(KeyboardInterrupt()), name="a")
        with self.assertRaises(KeyboardInterrupt):
            self.runner.run(a, job="digest")
        self.assertEqual(self.led._q("SELECT status FROM runs WHERE job='digest'")[0]["status"], "interrupted")

    def test_mark_after_effect_only_live(self):
        a = FunctionAgent(lambda c, v: "ok", name="a")
        # dry: не метим
        self.runner.run(a, dry_run=True, mark=("task", "k1"))
        self.assertFalse(self.led.done("task", "k1"))
        # live: метим после успеха
        self.runner.run(a, dry_run=False, mark=("task", "k1"))
        self.assertTrue(self.led.done("task", "k1"))


if __name__ == "__main__":
    unittest.main()
