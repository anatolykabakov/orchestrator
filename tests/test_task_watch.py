"""Ревью задач по профилю (care/task_watch): закрыта — выполнены ли условия, висит — пост в канал профиля."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.care import task_watch as TW
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings

PROF = {"title": "Задачи AW", "jql": "labels in (aw)", "channel": "ch", "closed_days": 1, "stale_days": 5}
CLOSED = {
    "key": "ADAS-1",
    "summary": "дедупликация MQTT",
    "assignee": "Roman",
    "resolved": "2026-11-19T10:00",
    "description": "Что сделать: включить дедупликацию. После мержа проверить на машинах, ушли ли проблемы.",
    "updated": "2026-11-19T10:00",
}
STALE = {"key": "ADAS-2", "summary": "логгер", "assignee": "Vlad", "updated": "2026-11-10T10:00+0000"}


class _Jira:
    def __init__(self):
        self.queries = []

    def search(self, jql, limit=20):
        self.queries.append(jql)
        return [dict(CLOSED)] if "Done" in jql else [dict(STALE)]

    def comments_full(self, key):
        return [{"author": "Nikita", "at": "2026-09-28", "body": "После мержа — проверить, что дедуп включён везде."}]


class TestTaskWatch(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.posts = []
        mm = SimpleNamespace(_c=lambda: SimpleNamespace(create_post=lambda ch, text: self.posts.append((ch, text))))
        self.jira = _Jira()
        self.ctx = Context(
            Settings({"task_watch": {"aw": PROF}}),
            SimpleNamespace(jira=self.jira, mattermost=mm, gitlab=SimpleNamespace(), opencode=object()),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )

    def run_once(self, answer):
        with (
            mock.patch("orchestrator.agents.care.ticket_mrs.all_mrs", return_value=[]),
            mock.patch.object(TW.work, "turn", return_value=(answer, "")),
        ):
            return TW.report(self.ctx, TW.collect(self.ctx, {"profile": "aw"}))

    def test_not_done_needs_a_real_quote_and_posts_once(self):
        r = self.run_once(
            {
                "done": False,
                "summary": "s",
                "missing": [
                    {
                        "quote": "После мержа проверить на машинах, ушли ли проблемы",
                        "missing": "проверки на машинах нет",
                    },
                    {"quote": "выдуманное условие которого нет", "missing": "x"},
                ],
            }
        )
        self.assertEqual((r["not_done"], r["stale"]), (1, 1))
        ch, text = self.posts[0]
        self.assertEqual(ch, "ch")
        self.assertIn("⚠️ закрыта, условия закрытия не выполнены: [ADAS-1]", text)
        self.assertIn("«После мержа проверить на машинах, ушли ли проблемы» — проверки на машинах нет", text)
        self.assertNotIn("выдуманное", text)
        self.assertIn("⏳ без движения", text)
        self.assertIn("ADAS-2", text)
        self.run_once({"done": True, "missing": []})  # всё уже сказано — второго поста нет
        self.assertEqual(len(self.posts), 1)

    def test_done_is_reported_as_closed(self):
        self.run_once({"done": True, "summary": "всё на месте", "missing": []})
        self.assertIn("✅ закрыта: [ADAS-1]", self.posts[0][1])

    def test_profile_required(self):
        with self.assertRaises(ValueError):
            TW.collect(self.ctx, {"profile": "nope"})


if __name__ == "__main__":
    unittest.main()
