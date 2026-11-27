"""28.11 (тред adas-aw): на одну просьбу — четыре сообщения демона. Теперь: 👀, один ответ новым сообщением; долгая
работа — «Взял в работу» правится на итог (удалять посты учётка не может — 403); 👀 → ✅ / ❌."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.inbox import status
from orchestrator.core.context import Logger
from orchestrator.core.ledger import Ledger


class FakeMM:
    def __init__(self):
        self.posts, self.reactions, self.n = {}, set(), 0

    def reply(self, channel_id, text, root_id=None, role="chat"):
        self.n += 1
        pid = f"bot{self.n}"
        self.posts[pid] = text
        return pid

    def edit(self, post_id, text, role="chat"):
        self.posts[post_id] = text

    def react(self, post_id, emoji):
        self.reactions.add((post_id, emoji))

    def unreact(self, post_id, emoji):
        self.reactions.discard((post_id, emoji))


class Ctx(SimpleNamespace):
    def effect(self, action, target, fn, **kw):
        return fn()


class TestChatStatus(unittest.TestCase):
    MSG = {"post_id": "u1", "channel_id": "c1", "root_id": ""}

    def setUp(self):
        self.mm = FakeMM()
        self.ctx = Ctx(
            ledger=Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3")),
            services=SimpleNamespace(mattermost=self.mm),
            settings={},
            dry_run=False,
            log=Logger(quiet=True),
        )

    def test_quick_answer_is_one_message_with_action_lines(self):
        status.begin(self.ctx, self.MSG)
        self.assertEqual(self.mm.posts, {})  # без заглушки
        self.assertIn(("u1", "eyes"), self.mm.reactions)
        status.note(self.ctx, self.MSG, "не делаю «ticket»: не просили")
        status.finish(self.ctx, self.MSG, "Ответ.")
        self.assertEqual(list(self.mm.posts.values()), ["Ответ.\n\nне делаю «ticket»: не просили"])
        self.assertEqual(self.mm.reactions, {("u1", "white_check_mark")})

    def test_queued_work_keeps_placeholder_until_result(self):
        status.begin(self.ctx, self.MSG)
        status.note(self.ctx, self.MSG, "взял: MR в appware — итог напишу сюда")
        status.pending({"items": [{"to": {"mm": self.MSG}}]})
        status.finish(self.ctx, self.MSG, "Сделаю.")
        self.assertEqual(list(self.mm.posts.values()), ["Сделаю.\n\nвзял: MR в appware — итог напишу сюда"])
        self.assertIn(("u1", "eyes"), self.mm.reactions)  # работа идёт
        status.finish(self.ctx, self.MSG, "Сделал: MR !1")  # итог из очереди (другой прогон — хода нет)
        self.assertEqual(list(self.mm.posts.values()), ["Сделал: MR !1"])  # «взял…» поправлен на итог, не новый пост
        self.assertEqual(self.mm.n, 1)
        self.assertEqual(self.mm.reactions, {("u1", "white_check_mark")})

    def test_failure_marks_x(self):
        status.begin(self.ctx, self.MSG)
        status.drop(self.MSG)  # промежуточный сбой: ничего не пишем, 👀 остаётся
        self.assertEqual(self.mm.posts, {})
        status.finish(self.ctx, self.MSG, "не получилось (3 попытки): X", ok=False)
        self.assertEqual(list(self.mm.posts.values()), ["не получилось (3 попытки): X"])
        self.assertEqual(self.mm.reactions, {("u1", "x")})


if __name__ == "__main__":
    unittest.main()
