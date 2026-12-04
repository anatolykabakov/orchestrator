"""selfcheck: поломка → ❗, смена версии пакета → строка, всё в порядке → тишина."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.infra import selfcheck as S
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


class TestSelfcheck(unittest.TestCase):
    def _ctx(self):
        tmp = tempfile.mkdtemp(prefix="sc_")
        return Context(
            Settings({}), SimpleNamespace(), Ledger(os.path.join(tmp, "l.sqlite3")), Logger(quiet=True), dry_run=False
        )

    def test_all_ok_is_silent(self):
        ctx = self._ctx()
        with (
            mock.patch.object(S, "_tests", return_value=(True, "OK")),
            mock.patch.object(S, "_bag_frame", return_value=(True, "ok")),
            mock.patch("orchestrator.agents.infra.netcheck.probe", return_value={"ok": True, "problems": []}),
            mock.patch.object(S, "_versions", return_value={"protobuf": "6.30"}),
        ):
            S.run(ctx, None)
            S.run(ctx, None)
        self.assertEqual(ctx.reports, [])

    def test_broken_bag_and_version_change_reported(self):
        ctx = self._ctx()
        ctx.ledger.set_state("selfcheck.versions", json.dumps({"protobuf": "6.30"}))
        with (
            mock.patch.object(S, "_tests", return_value=(True, "OK")),
            mock.patch.object(S, "_bag_frame", return_value=(False, "BAG_X t: кадр не читается")),
            mock.patch("orchestrator.agents.infra.netcheck.probe", return_value={"ok": True, "problems": []}),
            mock.patch.object(S, "_versions", return_value={"protobuf": "7.36.2"}),
        ):
            S.run(ctx, None)
        self.assertTrue(any("❗ чтение бэга: BAG_X" in r for r in ctx.reports))
        self.assertTrue(any("protobuf 6.30 → 7.36.2" in r for r in ctx.reports))


class MM:
    def __init__(self, up=True):
        self.up, self.sent = up, []

    def post(self, target, text):
        if not self.up:
            raise OSError("mm недоступен")
        self.sent.append(text)


class TestNetcheck(unittest.TestCase):
    def _ctx(self, mm):
        tmp = tempfile.mkdtemp(prefix="nc_")
        return Context(
            Settings({"notify": {"channel": "c"}}),
            SimpleNamespace(mattermost=mm),
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
        )

    def test_down_notified_once_retried_until_delivered_then_recovery(self):
        from orchestrator.agents.infra import netcheck as N

        mm = MM(up=False)
        ctx = self._ctx(mm)
        down = {"ok": False, "problems": ["GitLab: URLError: timed out"]}
        with mock.patch.object(N, "probe", return_value=down):
            N.run(ctx, None)  # MM тоже лежит — не ушло
            self.assertEqual(mm.sent, [])
            mm.up = True
            N.run(ctx, None)  # ушло
            N.run(ctx, None)  # повторно не шлём
        self.assertEqual(len(mm.sent), 1)
        self.assertIn("❗ корп-сеть недоступна", mm.sent[0])
        self.assertIn("netbird up", mm.sent[0])
        with mock.patch.object(N, "probe", return_value={"ok": True, "problems": []}):
            N.run(ctx, None)
            N.run(ctx, None)
        self.assertEqual(len(mm.sent), 2)
        self.assertIn("восстановилась", mm.sent[1])

    def test_recovery_does_not_wait_for_mattermost(self):
        """24.11: сеть вернулась, Mattermost 503 — «восстановилась» не ушло, но work не должен стоять."""
        import json

        from orchestrator.agents.infra import netcheck as N

        mm = MM(up=False)
        ctx = self._ctx(mm)
        ctx.ledger.set_state("netcheck.state", json.dumps({"ok": False, "since": "x", "notified": True}))
        with mock.patch.object(N, "probe", return_value={"ok": True, "problems": []}):
            N.run(ctx, None)
        self.assertEqual(json.loads(ctx.ledger.get_state("netcheck.state")), {"ok": True})

    def test_all_ok_silent(self):
        from orchestrator.agents.infra import netcheck as N

        mm = MM()
        ctx = self._ctx(mm)
        with mock.patch.object(N, "probe", return_value={"ok": True, "problems": []}):
            N.run(ctx, None)
        self.assertEqual(mm.sent, [])


if __name__ == "__main__":
    unittest.main()


class TestAuthCheck(unittest.TestCase):
    def test_auth_change_reported_once(self):
        from orchestrator.agents.infra import netcheck as N

        class Jira:
            def __init__(self):
                self.ok = False

            def search(self, *a, **k):
                if not self.ok:
                    raise PermissionError("401")
                return []

        mm, jira = MM(up=True), Jira()
        mm.me = lambda: {"id": "me"}
        tmp = tempfile.mkdtemp(prefix="au_")
        ctx = Context(
            Settings({"notify": {"channel": "c"}}),
            SimpleNamespace(mattermost=mm, jira=jira),
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
        )
        with mock.patch.object(N, "probe", return_value={"ok": True, "problems": []}):
            N.run(ctx, None)
            N.run(ctx, None)
            jira.ok = True
            N.run(ctx, None)
        self.assertEqual(len(mm.sent), 2)
        self.assertIn("Jira: авторизация не проходит", mm.sent[0])
        self.assertIn("Jira: авторизация снова работает", mm.sent[1])
