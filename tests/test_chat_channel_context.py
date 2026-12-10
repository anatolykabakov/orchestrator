"""@qwen отдельным сообщением в канале: контекст — лента канала до вызова (20.11: «проанализируй проблему в
чате» после сообщений Даниила про motion_planning ушло в мой LMB!182 — бот ленты не видел)."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.chat import mm as MM
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


class _Mm:
    def channel_posts(self, channel_id, since_s):
        return [
            {"post_id": "a", "root_id": "a", "author": "me", "at": 100.0, "text": "ссылка на lmb!182"},
            {
                "post_id": "b",
                "root_id": "b",
                "author": "daniil",
                "at": 200.0,
                "text": "локу (motion planning) ломают скачки времени",
            },
            {"post_id": "r", "root_id": "x", "author": "nik", "at": 210.0, "text": "ответ в чужом треде"},
            {
                "post_id": "q",
                "root_id": "q",
                "author": "me",
                "at": 300.0,
                "text": "@qwen проанализируй проблему в чате",
            },
            {"post_id": "z", "root_id": "z", "author": "daniil", "at": 400.0, "text": "после вызова"},
        ]


class TestChannelContext(unittest.TestCase):
    def test_root_call_gets_channel_feed_before_it(self):
        ctx = Context(
            Settings({}),
            SimpleNamespace(mattermost=_Mm()),
            Ledger(os.path.join(tempfile.mkdtemp(), "l.db")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        msg = {"post_id": "q", "root_id": "", "channel_id": "c", "ts": 300.0, "text": "@qwen проанализируй"}
        block = MM.thread_block(ctx, msg)
        self.assertIn("ЛЕНТА КАНАЛА", block)
        self.assertIn("daniil: локу (motion planning)", block)
        self.assertNotIn("чужом треде", block)
        self.assertNotIn("после вызова", block)
        self.assertNotIn("проанализируй", block)
        self.assertEqual(MM.thread_block(ctx, {**msg, "dm": True}), "")


class TestTicketOnlyWhenAsked(unittest.TestCase):
    def test_ticket_needs_explicit_ask(self):
        from orchestrator.agents.chat.actions import _ticket_asked

        ask = lambda q: _ticket_asked(None, SimpleNamespace(query=q))  # noqa: E731
        self.assertTrue(ask("@qwen разбери проблему из этого треда и предложи решение"))  # причина отказа
        self.assertEqual(ask("@qwen заведи задачу и разбери беги"), "")
        self.assertEqual(ask("@qwen оформи это тикетом"), "")

    def test_do_new_only_when_asked_to_do(self):
        from orchestrator.agents.chat.actions import _do_asked

        do = lambda q, arg="new": _do_asked(None, SimpleNamespace(query=q, arg=arg, new="ADAS-9"))  # noqa: E731
        # 10.12 appware!400: просили только завести — глаголы в тексте задачи не просьба сделать
        self.assertTrue(
            do("заведи задачу AccessibleMqttNode через RegisterNode. Добавь тест на обращение до регистрации.")
        )
        self.assertEqual(do("заведи задачу и сделай"), "")
        self.assertEqual(do("сделай правки в аддоне, создай мр"), "")  # без «задачи» тикет — носитель правок
        self.assertEqual(do("заведи задачу", arg="ADAS-1"), "")  # чужой ключ — не про новый тикет


if __name__ == "__main__":
    unittest.main()
