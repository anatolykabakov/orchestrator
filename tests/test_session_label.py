"""Заголовки сессий демона: «[ADAS-N] …», «[navigation!430] …», «[чат] …» — группировка на странице сессий (27.11)."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.shared import session as taskctx
from orchestrator.core.ledger import Ledger
from orchestrator.core.services.engines import opencode as O
from orchestrator.core.services.engines import opencode_server as S


class SessionLabel(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(taskctx.session_label("opencode.session.ADAS-55566"), "ADAS-55566")
        self.assertEqual(
            taskctx.session_label("opencode.session.mr-adas-software-navigation-navigation-430"), "navigation!430"
        )
        self.assertEqual(taskctx.session_label("opencode.session.thread-18j3abc"), "чат")
        self.assertEqual(taskctx.session_label("opencode.session.something"), "")

    def test_prefix_once_after_title_appears(self):
        calls = []
        titles = iter(["", "rc package review", "[ADAS-1] rc package review"])

        def api(srv, method, path, body=None):
            calls.append((method, body))
            return {"data": {"title": next(titles)}} if method == "GET" else {}

        eng = O.OpencodeService.__new__(O.OpencodeService)
        eng.log, eng.server = None, True
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        ctx = SimpleNamespace(ledger=led, dry_run=False)
        with (
            mock.patch.object(S, "session_api", side_effect=api),
            mock.patch.object(O.OpencodeService, "_srv", return_value={}),
        ):
            taskctx.label_session(ctx, "opencode.session.ADAS-1", "ses_x", eng)  # заголовка ещё нет — ждём
            self.assertEqual(led.get_state("session.labeled.ses_x", ""), "")
            taskctx.label_session(ctx, "opencode.session.ADAS-1", "ses_x", eng)  # появился — префикс
            self.assertIn(("PATCH", {"title": "[ADAS-1] rc package review"}), calls)
            n = len(calls)
            taskctx.label_session(ctx, "opencode.session.ADAS-1", "ses_x", eng)  # уже помечен — без запросов
            self.assertEqual(len(calls), n)


if __name__ == "__main__":
    unittest.main()
