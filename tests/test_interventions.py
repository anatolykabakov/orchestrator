"""interventions: мои ручные коммиты / комментарии / просьбы за неделю → сводка и кандидаты в сценарии."""

import datetime as dt
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.reports import interventions as IV
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services.disclosure import mark


class TestInterventions(unittest.TestCase):
    def test_collect_and_review(self):
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "traces"))
        led = Ledger(os.path.join(tmp, "l.sqlite3"))
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=9)).isoformat()
        commits = [
            {"id": "a" * 40, "committed_date": now, "author_name": "Anatoly", "title": "Restore fusa pin"},
            {"id": "b" * 40, "committed_date": now, "author_name": "Anatoly", "title": "daemon fix"},
            {"id": "c" * 40, "committed_date": now, "author_name": "CI Robot", "title": "lint"},
            {"id": "d" * 40, "committed_date": old, "author_name": "Anatoly", "title": "old"},
        ]
        led.set_state("pushed." + "b" * 40, "1")
        gl = SimpleNamespace(
            live=True,
            cli=SimpleNamespace(json=lambda m, p: commits),
            open_mrs=lambda: [{"id": "g/adcu!2830", "mine": True}],
        )
        jira = SimpleNamespace(
            search=lambda jql, limit=30: [{"key": "ADAS-1"}],
            comments_full=lambda k: [
                {"login": "me", "at": time.time(), "body": "проверил на стенде"},
                {"login": "me", "at": time.time(), "body": mark("ответ", "jira", where="jira")},
                {"login": "ivan", "at": time.time(), "body": "чужой"},
            ],
        )
        led.audit("chat.reply", "p1", "ok", "что пишет демон")
        oc = SimpleNamespace(
            run_json=lambda prompt, **kw: ({"ideas": [{"what": "вернуть пин (1)", "how": "scenarios"}]}, "s")
        )
        ctx = Context(
            Settings({"workspace": tmp}),
            SimpleNamespace(gitlab=gl, jira=jira, engine=oc),
            led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        with mock.patch("orchestrator.core.services.identity.login", return_value="me"):
            data = IV.collect(ctx, None)
        self.assertEqual(data["commits"], ["adcu!2830: aaaaaaaaa Restore fusa pin"])
        self.assertEqual(data["comments"], ["ADAS-1: проверил на стенде"])
        self.assertEqual(data["requests"], ["reply: что пишет демон"])
        out = IV.review(ctx, data)
        self.assertEqual(out["counts"], {"commits": 1, "comments": 1, "requests": 1})
        self.assertIn("кандидат в сценарий: вернуть пин (1)", ctx.reports[0])


if __name__ == "__main__":
    unittest.main()
