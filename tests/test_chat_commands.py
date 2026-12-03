"""Команды чата — через решение модели (03.12): блок actions → проверка и рамки кодом → исполнитель → факт в тред.

До 03.12 9 команд ловил регэксп ^…$ до модели: «закрой задачу» без ключа и «мои MR статус» уходили модели, у которой
этих действий не было. Здесь — путь после хода модели (actions + _run_actions), как в mm.answer.
"""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents import capabilities as caps
from orchestrator.agents.inbox import mm as MM
from orchestrator.agents.inbox import mm_actions as A
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.tests._mm_patch import patch_mm

MSG = {"post_id": "p1", "channel_id": "c1", "root_id": "", "author": "anatoly.kabakov", "text": ""}
NEW = ("close", "to_review", "lessons", "describe", "digest")


def _ctx():
    tmp = tempfile.mkdtemp()
    return Context(
        Settings({}),
        SimpleNamespace(gitlab=None, jira=None),
        Ledger(os.path.join(tmp, "l.sqlite3")),
        Logger(quiet=True),
        dry_run=False,
        run_id="r1",
    )


def _block(*acts: str) -> str:
    return 'ок\n```json\n{"actions": [' + ", ".join(acts) + "]}\n```"


class ChatCommandsTest(unittest.TestCase):
    def setUp(self):
        self.ctx, self.sent = _ctx(), []
        for p in (
            patch_mm("_send", lambda ctx, msg, text: self.sent.append(text)),
            patch_mm("_reply", lambda ctx, msg, text: self.sent.append(text) or len(text)),
            mock.patch.object(MM.core, "mark", lambda *a: None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _run(self, *acts, tgt=None):
        text, parsed, broken = MM.actions(_block(*acts))
        self.assertFalse(broken)
        return MM._run_actions(self.ctx, MSG, "запрос", text, parsed, tgt or {})

    def test_registered_with_prompt_lines(self):
        hints = caps.hints("mm")
        for name in NEW:
            self.assertIn(name, caps.names("mm"))
            self.assertIn(f'{{"{name}": ', hints)

    def test_close_ticket_from_thread(self):
        """«закрой задачу» в треде задачи: ключ — из разговора; результат пишет код."""
        with mock.patch(
            "orchestrator.agents.care.tickets.close.close_by_command", return_value="ADAS-7: не закрываю — открыт !5"
        ) as cb:
            out = self._run('{"close": "эту задачу"}', tgt={"ticket": "ADAS-7"})
        cb.assert_called_once_with(self.ctx, "ADAS-7")
        self.assertIn("ADAS-7: не закрываю — открыт !5", self.sent)
        self.assertEqual(out["actions"][0]["close"]["close"], "ADAS-7: не закрываю — открыт !5")

    def test_close_without_ticket_refused(self):
        with mock.patch("orchestrator.agents.care.tickets.close.close_by_command") as cb:
            out = self._run('{"close": "эту"}')
        cb.assert_not_called()
        self.assertIn("refused", out["actions"][0]["close"])
        self.assertTrue(any("назови ключ" in s for s in self.sent))

    def test_two_closes_each_checked(self):
        with mock.patch(
            "orchestrator.agents.care.tickets.close.close_by_command", side_effect=lambda ctx, k: f"{k}: ok"
        ) as cb:
            self._run('{"close": "adas-1"}', '{"close": "ADAS-2"}')
        self.assertEqual([c.args[1] for c in cb.call_args_list], ["ADAS-1", "ADAS-2"])

    def test_close_by_other_asks(self):
        """Рамки автономии: закрытие по просьбе не владельца — решаю я."""
        call = caps.Call(arg="ADAS-1", owner=False, msg=MSG)
        self.assertEqual(caps.can(self.ctx, "close", call, "mm")[0], "ask")

    def test_to_review(self):
        with mock.patch(
            "orchestrator.agents.care.tickets.analysis_review.review_by_command", return_value="переведена"
        ) as rb:
            self._run('{"to_review": "ADAS-9"}')
        rb.assert_called_once_with(self.ctx, "ADAS-9")

    def test_lessons_accept_and_reject(self):
        self.assertEqual(A._lessons_arg("ADAS-9 accept"), ("accept", None))
        self.assertEqual(A._lessons_arg("ADAS-9 reject"), ("reject", None))
        self.assertEqual(A._lessons_arg("ADAS-9 reject 2"), ("reject", 2))
        self.assertEqual(A._lessons_arg("ADAS-9 отклони урок 3"), ("reject", 3))
        from orchestrator.agents.care.tickets import lessons

        with (
            mock.patch.object(lessons, "reject", return_value="отклонил №2") as rj,
            mock.patch.object(lessons, "accept", return_value="дописал") as ac,
        ):
            self._run('{"lessons": "ADAS-9 reject 2"}', '{"lessons": "ADAS-9 accept"}')
        rj.assert_called_once_with(self.ctx, "ADAS-9", 2)
        ac.assert_called_once_with(self.ctx, "ADAS-9")

    def test_describe_mr_from_thread_and_digest_queued(self):
        self._run('{"describe": "этот MR"}', tgt={"mr": {"id": "adas/x/nav!5", "mine": True}})
        self._run('{"digest": "all"}')
        kinds = {(w["kind"], w["key"]) for w in self.ctx.ledger.work_items("queued")}
        self.assertEqual(kinds, {("chat.describe", "p1"), ("chat.digest", "p1")})
        item = next(w for w in self.ctx.ledger.work_items("queued") if w["kind"] == "chat.describe")
        self.assertIn("adas/x/nav!5", str(item["payload"]))

    def test_describe_without_mr_refused(self):
        out = self._run('{"describe": "опиши"}')
        self.assertIn("refused", out["actions"][0]["describe"])
        self.assertEqual(self.ctx.ledger.work_items("queued"), [])

    def test_unbacked_claims(self):
        """Слова «закрыл / перевёл в ревью / принял уроки» без блока — ответ помечается."""
        self.assertTrue(MM.unbacked_claim("Закрыл ADAS-7, все MR смержены."))
        self.assertTrue(MM.unbacked_claim("Перевёл задачу в ревью."))
        self.assertTrue(MM.unbacked_claim("Принял уроки по ADAS-9"))
        self.assertFalse(MM.unbacked_claim("ADAS-7 можно закрывать: !5 смержен."))


if __name__ == "__main__":
    unittest.main()
