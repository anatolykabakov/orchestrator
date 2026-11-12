"""inbox: общее ядро адаптеров (запрос, сессия, вердикты, дедуп, лимиты)."""

import unittest
from types import SimpleNamespace

from orchestrator.agents.inbox import core
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


def _ctx(settings=None, dry=False):
    return Context(Settings(settings or {}), SimpleNamespace(), Ledger(), Logger(quiet=True), dry_run=dry)


class TestInboxCore(unittest.TestCase):
    def test_session_for(self):
        R = core.Request
        # тикет → сессия задачи (Jira, мой MR); ключи — прежние, они уже в ledger
        self.assertEqual(core.session_for(R("jira", ticket="ADAS-1"), "t"), ("opencode.session.ADAS-1", True))
        mine = {"id": "g/p!1", "mine": True}
        self.assertEqual(core.session_for(R("gitlab", ticket="ADAS-1", mr=mine), "t"),
                         ("opencode.session.ADAS-1", True))
        # чужой MR / нет тикета → сессия треда, которую строит адаптер
        self.assertEqual(core.session_for(R("gitlab_chat", ticket="ADAS-1", mr={"id": "x", "mine": False}), "t"),
                         ("t", False))
        self.assertEqual(core.session_for(R("mm"), "opencode.session.thread-p1"),
                         ("opencode.session.thread-p1", False))

    def test_by_n(self):
        data = {"items": [{"n": "#2", "v": "a"}, {"n": "x"}, {"n": 1, "v": "b"}]}
        self.assertEqual(core.by_n(data), {2: {"n": "#2", "v": "a"}, 1: {"n": 1, "v": "b"}})
        self.assertEqual(core.by_n(data, lambda it: it.get("v")), {2: "a", 1: "b"})
        self.assertEqual(core.by_n(None), {})

    def test_mark_dry_and_seen(self):
        ctx = _ctx(dry=True)
        core.mark(ctx, "jc_seen", "5")
        self.assertFalse(core.seen(ctx, "jc_seen", "5"))  # dry не мутирует дедуп
        ctx = _ctx()
        core.mark(ctx, "jc_seen", "5", "")
        self.assertTrue(core.seen(ctx, "jc_seen", "5"))
        self.assertFalse(core.seen(ctx, "jc_seen", ""))

    def test_limit(self):
        self.assertEqual(core.limit(_ctx(), "jira_comments", "max_works", 3), 3)
        self.assertEqual(core.limit(_ctx({"inbox": {"max_works": 1}}), "jira_comments", "max_works", 3), 1)
        both = {"inbox": {"max_works": 1}, "jira_comments": {"max_works": 2}}
        self.assertEqual(core.limit(_ctx(both), "jira_comments", "max_works", 3), 2)

    def test_to_human(self):
        got = []
        ctx = SimpleNamespace(report=lambda target, text, once=None: got.append((target["id"], text, once)))
        core.to_human(ctx, {"id": "ADAS-1"}, "[коммент](u)", "решай", once="jc:5")
        self.assertEqual(got, [("ADAS-1", "❗ к тебе: [коммент](u) — решай", "jc:5")])

    def test_registry_names_kept(self):
        from orchestrator.core import registry

        registry.load_all()
        for name in ("gitlab_comments", "jira_comments"):
            self.assertIn(name, registry.list_pipelines())


if __name__ == "__main__":
    unittest.main()
