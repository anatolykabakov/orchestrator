"""28.11 (тред adas-aw): на одну просьбу — четыре сообщения демона. Теперь: 👀, один ответ новым сообщением; долгая
работа — «Взял в работу» правится на итог (удалять посты учётка не может — 403); 👀 → ✅ / ❌."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.shared import status
from orchestrator.core.context import Logger
from orchestrator.core.ledger import Ledger


class FakeMM:
    def __init__(self):
        self.posts, self.reactions, self.n, self.files = {}, set(), 0, {}

    def reply(self, channel_id, text, root_id=None, role="chat", files=None):
        self.n += 1
        pid = f"bot{self.n}"
        self.posts[pid] = text
        if files:
            self.files[pid] = list(files)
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
    TO = status.mm(MSG)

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
        status.begin(self.ctx, self.TO)
        self.assertEqual(self.mm.posts, {})  # без заглушки
        self.assertIn(("u1", "eyes"), self.mm.reactions)
        status.say(self.ctx, self.TO, "не делаю «ticket»: не просили")
        status.finish(self.ctx, self.TO, "Ответ.")
        self.assertEqual(list(self.mm.posts.values()), ["Ответ.\n\nне делаю «ticket»: не просили"])
        self.assertEqual(self.mm.reactions, {("u1", "white_check_mark")})

    def test_queued_work_keeps_placeholder_until_result(self):
        status.begin(self.ctx, self.TO)
        status.say(self.ctx, self.TO, "взял: MR в appware — итог напишу сюда")
        status.pending(self.TO)
        status.finish(self.ctx, self.TO, "Сделаю.")
        self.assertEqual(list(self.mm.posts.values()), ["Сделаю.\n\nвзял: MR в appware — итог напишу сюда"])
        self.assertIn(("u1", "eyes"), self.mm.reactions)  # работа идёт
        status.finish(self.ctx, self.TO, "Сделал: MR !1")  # итог из очереди (другой прогон — хода нет)
        self.assertEqual(list(self.mm.posts.values()), ["Сделал: MR !1"])  # «взял…» поправлен на итог, не новый пост
        self.assertEqual(self.mm.n, 1)
        self.assertEqual(self.mm.reactions, {("u1", "white_check_mark")})

    def test_attach_plot_goes_as_new_message_not_edit(self):
        """04.12 (тред про графики по бегам): файл orcbags — вложением к итогу; «Взял…» правкой файл не получит."""
        plots = tempfile.mkdtemp()
        png = os.path.join(plots, "imu.png")
        open(png, "wb").write(b"x" * 10)
        os.environ["ORC_PLOTS_DIR"] = plots
        self.addCleanup(os.environ.pop, "ORC_PLOTS_DIR", None)
        status.begin(self.ctx, self.TO)
        status.pending(self.TO)
        status.finish(self.ctx, self.TO, "Взял в работу")
        with self.assertRaises(ValueError):  # чужие файлы не прикладываются
            status.attach(self.ctx, self.TO, "/etc/passwd")
        with self.assertRaises(ValueError):
            status.attach(self.ctx, self.TO, os.path.join(plots, "..", "secrets.env"))
        status.attach(self.ctx, self.TO, png)  # фоновый ход (run_queued): хода begin нет — заводится
        status.finish(self.ctx, self.TO, "Период IMU ровный")
        self.assertEqual(self.mm.posts["bot1"], "итог — ниже ↓")
        self.assertEqual(self.mm.posts["bot2"], "Период IMU ровный")
        self.assertEqual(self.mm.files, {"bot2": [os.path.realpath(png)]})
        self.assertEqual(self.mm.reactions, {("u1", "white_check_mark")})

    def test_background_turn_attaches_from_actions_block(self):
        """Фоновый ход блок действий не исполняет, кроме attach своих файлов; чужой путь — строкой, ход не падает."""
        from unittest import mock

        from orchestrator.agents.chat import mm

        plots = tempfile.mkdtemp()
        png = os.path.join(plots, "p.png")
        open(png, "wb").write(b"x")
        os.environ["ORC_PLOTS_DIR"] = plots
        self.addCleanup(os.environ.pop, "ORC_PLOTS_DIR", None)
        self.ctx.run_id = "r"
        answer = f'Готово.\n```json\n{{"actions": [{{"attach": "{png}"}}, {{"attach": "/etc/hosts"}}, {{"do": "X-1"}}]}}\n```'
        with mock.patch.object(mm, "chat_turn", return_value=answer):
            mm.run_queued(self.ctx, {"to": self.TO, "bg_task": "графики"})
        ((pid, text),) = self.mm.posts.items()
        self.assertTrue(text.startswith("Готово.") and "не прикладываю" in text and "actions" not in text)
        self.assertEqual(self.mm.files[pid], [os.path.realpath(png)])

    def test_failure_marks_x(self):
        status.begin(self.ctx, self.TO)
        status.drop(self.TO)  # промежуточный сбой: ничего не пишем, 👀 остаётся
        self.assertEqual(self.mm.posts, {})
        status.finish(self.ctx, self.TO, "не получилось (3 попытки): X", ok=False)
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
        to = status.gl("g/p!1", "t1")
        status.begin(self.ctx, to, note=77)
        self.assertIn(("77", "eyes"), gl.awards)
        status.pending(to)
        status.finish(self.ctx, to, "Взял правку")
        status.finish(self.ctx, to, "Сделал: abc123")
        self.assertEqual(gl.n, 1)  # одна нота: «взял» поправлена на итог
        self.assertEqual(gl.notes["1"], "Сделал: abc123\n\n<!--qwen-agent-->")  # метка бота на месте
        self.assertEqual(gl.awards, {("77", "white_check_mark")})

    def test_one_request_two_works_and_ci_stay_in_one_note(self):
        """08.12 tsr!82: «Убери так же в tlr» → задания в tlr и adcu; было: «Сделал» + «CI зелёный» + «Сделал» +
        «CI красный» четырьмя нотами. Теперь одна нота: итоги дописываются, строка CI по MR — последняя."""
        gl = FakeGL()
        self.ctx.services.gitlab = gl
        to = status.gl("g/tsr!82", "t1")
        status.remember_ack(self.ctx, to, gl.reply_thread("g/tsr!82", "t1", "Взял: tlr, adcu"))
        status.finish(self.ctx, to, "Сделал: tlr")
        status.update(self.ctx, to, "CI tlr зелёный", tag="g/tlr!61")
        status.finish(self.ctx, to, "Сделал: adcu")
        status.update(self.ctx, to, "CI adcu красный", tag="g/adcu!3047")
        status.update(self.ctx, to, "CI adcu зелёный", tag="g/adcu!3047")
        self.assertEqual(gl.n, 1)
        self.assertEqual(
            gl.notes["1"],
            "Сделал: tlr\n\nСделал: adcu\n\nCI tlr зелёный\n\nCI adcu зелёный\n\n<!--qwen-agent-->",
        )
        status.begin(self.ctx, to, note=90)  # новая просьба в том же треде — свой ответ
        status.finish(self.ctx, to, "Ответ")
        self.assertEqual(gl.n, 2)

    def test_mention_queued_work_is_silent_until_result(self):
        status.begin(self.ctx, self.TO)
        status.pending(self.TO)
        self.assertEqual(status.finish(self.ctx, self.TO, "", quiet=True), 0)
        self.assertEqual(self.mm.posts, {})
        self.assertIn(("u1", "eyes"), self.mm.reactions)  # работа идёт
        status.finish(self.ctx, self.TO, "Сделал: X")
        self.assertEqual(list(self.mm.posts.values()), ["Сделал: X"])
        self.assertEqual(self.mm.reactions, {("u1", "white_check_mark")})

    def test_mention_handed_to_owner_drops_eyes(self):
        status.begin(self.ctx, self.TO)
        status.finish(self.ctx, self.TO, "", quiet=True)
        self.assertEqual((self.mm.posts, self.mm.reactions), ({}, set()))


if __name__ == "__main__":
    unittest.main()
