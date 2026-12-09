"""Джобы по событиям (agents/events/handlers): watch будит только нужные джобы и только по своей единице."""

import os
import tempfile
import time
import unittest
from types import SimpleNamespace

from orchestrator.agents.events import wake
from orchestrator.agents.events.handlers import wake_jobs
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


class TestWake(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.ctx = Context(Settings({}), SimpleNamespace(), self.led, Logger(quiet=True), dry_run=False)
        for job in wake.FULL_MIN:  # полный обход только что был
            self.led.set_state(f"wake.full.{job}", str(time.time()))

    def _ev(self, kind, unit, mid="g/p!7"):
        return {"kind": kind, "unit": unit, "payload": {"mr": {"id": mid}}}

    def test_note_wakes_only_comments_for_that_mr(self):
        wake_jobs(self.ctx, self._ev("mr.note", "ADAS-1"))
        self.assertEqual(wake.gate(self.ctx, "gitlab-comments"), (False, {"g/p!7"}))
        self.assertIsNone(wake.gate(self.ctx, "fix-pipeline"))
        self.assertIsNone(wake.gate(self.ctx, "mr-review"))

    def test_head_wakes_precheck_pipeline_and_task_review_by_ticket(self):
        wake_jobs(self.ctx, self._ev("mr.head", "ADAS-1"))
        self.assertEqual(wake.gate(self.ctx, "precheck"), (False, {"g/p!7"}))
        self.assertEqual(wake.gate(self.ctx, "fix-pipeline"), (False, {"g/p!7"}))
        self.assertEqual(wake.gate(self.ctx, "task-review"), (False, {"ADAS-1"}))

    def test_mr_without_ticket_does_not_wake_task_review(self):
        wake_jobs(self.ctx, self._ev("mr.head", "mr:g/p!7"))
        self.assertIsNone(wake.gate(self.ctx, "task-review"))

    def test_review_and_ticket_events(self):
        wake_jobs(self.ctx, self._ev("mr.review", "mr:g/q!3", "g/q!3"))
        wake_jobs(self.ctx, {"kind": "ticket.updated", "unit": "ADAS-2", "payload": {"ticket": "ADAS-2"}})
        self.assertEqual(wake.gate(self.ctx, "mr-review"), (False, {"g/q!3"}))
        self.assertEqual(wake.gate(self.ctx, "jira-comments"), (False, {"ADAS-2"}))

    def test_full_scan_when_due(self):
        self.led.set_state("wake.full.gitlab-comments", "0")
        self.assertEqual(wake.gate(self.ctx, "gitlab-comments"), (True, set()))
        self.assertIsNone(wake.gate(self.ctx, "gitlab-comments"))

    def test_restart_mid_run_returns_taken_events(self):
        """09.12: рестарт посреди gitlab-comments — события tsr!82 пропадали до полного обхода (2 ч)."""
        wake.poke(self.ctx, "gitlab-comments", "g/p!7")
        self.assertEqual(wake.gate(self.ctx, "gitlab-comments"), (False, {"g/p!7"}))
        self.assertEqual(wake.restore(self.led, "gitlab-comments"), ["g/p!7"])  # прогон оборван
        self.assertEqual(wake.gate(self.ctx, "gitlab-comments"), (False, {"g/p!7"}))

    def test_finished_run_restores_nothing_new(self):
        wake.poke(self.ctx, "gitlab-comments", "g/p!7")
        wake.gate(self.ctx, "gitlab-comments")
        self.assertIsNone(wake.gate(self.ctx, "gitlab-comments"))  # следующий прогон пустой — взятое сброшено
        self.assertEqual(wake.restore(self.led, "gitlab-comments"), [])

    def test_cut_full_scan_is_repeated(self):
        self.led.set_state("wake.full.gitlab-comments", "0")
        wake.gate(self.ctx, "gitlab-comments")
        wake.restore(self.led, "gitlab-comments")
        self.assertEqual(wake.gate(self.ctx, "gitlab-comments"), (True, set()))


if __name__ == "__main__":
    unittest.main()
