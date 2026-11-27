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


class FakeGL:
    AGENT_MARK = "<!--qwen-agent-->"

    def __init__(self):
        self.notes, self.awards, self.n = {}, set(), 0

    def reply_thread(self, mr_id, thread, text, role="chat"):
        self.n += 1
        self.notes[str(self.n)] = text
        return str(self.n)

    def edit_note(self, mr_id, note_id, text, role="chat"):
        self.notes[note_id] = text

    def react_note(self, mr_id, note_id, emoji):
        self.awards.add((note_id, emoji))

    def unreact_note(self, mr_id, note_id, emoji):
        self.awards.discard((note_id, emoji))


class TestGitlabAndMention(TestChatStatus):
    def test_gl_fix_reply_becomes_result_and_keeps_agent_mark(self):
        gl = FakeGL()
        self.ctx.services.gitlab = gl
        status.begin_gl(self.ctx, "g/p!1", "t1", 77)
        self.assertIn(("77", "eyes"), gl.awards)
        status.pending({"items": [{"to": {"gl": {"mr": "g/p!1", "thread": "t1"}}}]})
        status.finish_gl(self.ctx, "g/p!1", "t1", "Взял правку")
        status.finish_gl(self.ctx, "g/p!1", "t1", "Сделал: abc123")
        self.assertEqual(gl.n, 1)  # одна нота: «взял» поправлена на итог
        self.assertEqual(gl.notes["1"], "Сделал: abc123\n\n<!--qwen-agent-->")  # метка бота на месте
        self.assertEqual(gl.awards, {("77", "white_check_mark")})

    def test_mention_queued_work_is_silent_until_result(self):
        status.begin(self.ctx, self.MSG)
        status.pending({"items": [{"to": {"mm": self.MSG}}]})
        self.assertEqual(status.finish(self.ctx, self.MSG, "", quiet=True), 0)
        self.assertEqual(self.mm.posts, {})
        self.assertIn(("u1", "eyes"), self.mm.reactions)  # работа идёт
        status.finish(self.ctx, self.MSG, "Сделал: X")
        self.assertEqual(list(self.mm.posts.values()), ["Сделал: X"])
        self.assertEqual(self.mm.reactions, {("u1", "white_check_mark")})

    def test_mention_handed_to_owner_drops_eyes(self):
        status.begin(self.ctx, self.MSG)
        status.finish(self.ctx, self.MSG, "", quiet=True)
        self.assertEqual((self.mm.posts, self.mm.reactions), ({}, set()))


if __name__ == "__main__":
    unittest.main()
