"""Задачу взяли в работу — тикет из бэклога в «В работе» (04.12 ADAS-55514: работа сдана, тикет всё ещё Backlog —
чат по статусу Jira ответил «работа не велась»)."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents import task as T
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeJira


class TestStartTicket(unittest.TestCase):
    def _ctx(self, settings=None):
        self.jira = FakeJira([])
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        return Context(
            Settings(settings or {}),
            SimpleNamespace(jira=self.jira),
            led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )

    def test_backlog_goes_in_progress(self):
        ctx = self._ctx()
        T._start_ticket(ctx, "ADAS-1", {"status": "Backlog", "status_category": "new"})
        self.assertEqual(self.jira.transitions, [("ADAS-1", "В работе")])

    def test_in_progress_or_review_untouched(self):
        ctx = self._ctx()
        T._start_ticket(ctx, "ADAS-1", {"status": "В работе", "status_category": "indeterminate"})
        T._start_ticket(ctx, "ADAS-2", {"status": "In Review", "status_category": "indeterminate"})
        self.assertEqual(self.jira.transitions, [])

    def test_autonomy_ask_keeps_status(self):
        ctx = self._ctx({"autonomy": {"ticket_status": {"owner": "ask"}}})
        T._start_ticket(ctx, "ADAS-1", {"status": "Backlog", "status_category": "new"})
        self.assertEqual(self.jira.transitions, [])

    def test_jira_failure_does_not_stop_task(self):
        ctx = self._ctx()

        def boom(*a, **kw):
            raise RuntimeError("нет перехода")

        self.jira.transition = boom
        T._start_ticket(ctx, "ADAS-1", {"status": "Backlog"})  # без исключения


if __name__ == "__main__":
    unittest.main()
