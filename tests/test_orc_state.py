"""orc_state: orc_status / orc_queue — картина из ledger для чата, только чтение."""

import json
import os
import tempfile
import unittest

from orchestrator.core.ledger import Ledger
from orchestrator.agents.mcp import orc_state as S


class TestOrcState(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.path = os.path.join(d, "ledger.sqlite3")
        led = Ledger(self.path)
        led.set_state(
            "task.ADAS-1.plan",
            json.dumps(
                {
                    "type": "feature",
                    "deliverable": "поле в DaDebug",
                    "steps": [{"repo": "a/x", "title": "добавить поле"}],
                }
            ),
        )
        led.set_state(
            "ticket_mrs.ADAS-1", json.dumps({"at": 0, "mrs": [{"id": "a/x!5", "project": "a/x", "state": "opened"}]})
        )
        led.set_state(
            "task_review.ADAS-1",
            json.dumps(
                {
                    "done": False,
                    "code_task": True,
                    "summary": "s",
                    "gaps": [{"quote": "добавить тест", "missing": "нет теста"}],
                }
            ),
        )
        led.set_state("task_review.ADAS-2", json.dumps({"code_task": False}))
        led.mark("notify", "jira_close.ask:ADAS-2:sig")
        led.work_enqueue("task_review.work", "ADAS-1@sig#a/x!5", "{}")
        led.audit("task_review", "ADAS-1", "gaps", "1 пробелов")
        led.start_run("r1", "task-review", "task_review", "interval", False)
        led.finish_run("r1", "error", "HTTP 429")

    def test_ticket_status(self):
        out = S.status("adas-1", S._RO(self.path))
        for s in (
            "план демона: тип feature",
            "x!5 opened",
            "MR смержено 0 из 1",
            "пробел: «добавить тест»",
            "work #1 task_review.work: queued",
            "task_review gaps",
        ):
            self.assertIn(s, out)

    def test_overview_and_queue(self):
        out = S.status("", S._RO(self.path))
        self.assertIn("- [ADAS-1](", out)
        self.assertNotIn("закрой ADAS-2", out)  # вопрос «закрыть?» по задаче-анализу снят
        self.assertIn("task-review: error HTTP 429", out)
        q = S.queue(S._RO(self.path))
        self.assertIn("work queued: 1", q)
        self.assertIn("task-review: error", q)

    def test_overview_says_what_work_was_done(self):
        """04.12 ADAS-55514: задача-анализ в Backlog со всеми влитыми MR — в списке были только статус Jira и «❗»,
        чат ответил «работа не велась». Теперь MR влито k из n; задачи без работы демона — так и сказано."""
        led = Ledger(self.path)
        led.set_state(
            "my_tickets",
            json.dumps(
                {
                    "at": 0,
                    "tickets": [
                        {"id": "ADAS-5", "status": "Backlog", "title": "check replay"},
                        {"id": "ADAS-6", "status": "Backlog", "title": "не начатая"},
                    ],
                }
            ),
        )
        led.set_state("task.ADAS-5.plan", json.dumps({"type": "analysis", "steps": []}))
        led.set_state(
            "ticket_mrs.ADAS-5",
            json.dumps({"at": 0, "mrs": [{"id": "a/r!75", "state": "merged"}, {"id": "a/b!132", "state": "merged"}]}),
        )
        out = S.status("", S._RO(self.path))
        line5 = next(ln for ln in out.splitlines() if "ADAS-5" in ln)
        line6 = next(ln for ln in out.splitlines() if "ADAS-6" in ln)
        self.assertIn("MR влито 2 из 2", line5)
        self.assertIn("демон по задаче не работал", line6)

    def test_overview_with_pending_lessons(self):
        """03.12: предложения уроков рядом с ledger — pending_commands читал ctx.settings, которого не было."""
        import time

        d = os.path.join(os.path.dirname(self.path), "lessons")
        os.makedirs(d)
        with open(os.path.join(d, "ADAS-3.json"), "w", encoding="utf-8") as f:
            json.dump({"at": time.time(), "items": []}, f)
        out = S.status("", S._RO(self.path))
        self.assertIn("`прими уроки ADAS-3`", out)
        self.assertIn("приму сам через", out)
