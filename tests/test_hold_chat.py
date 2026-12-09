"""Пауза MR по просьбе в чате (agents/shared/hold + mm pause/resume): поставить, снять, «паузы нет», чужой MR — отказ,
решение — блок действий модели."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.shared import capabilities as caps
from orchestrator.agents.chat import actions as A
from orchestrator.agents.shared import inbox, hold, status
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings

MINE = {"id": "adas/software/appware!376", "mine": True}


class _GL:
    def open_mrs(self):
        return [MINE, {"id": "adas/software/appware!375", "mine": False}]


def _ctx():
    tmp = tempfile.mkdtemp()
    return Context(
        Settings({}),
        SimpleNamespace(gitlab=_GL(), jira=None),
        Ledger(os.path.join(tmp, "l.sqlite3")),
        Logger(quiet=True),
        dry_run=False,
        run_id="r1",
    )


MSG = {"post_id": "p1", "channel_id": "c1", "root_id": "", "author": "anatoly.kabakov", "text": ""}
TO = status.mm(MSG)


def _hold(ctx, arg, tgt, on):
    return A._take_hold(ctx, caps.Call(arg=arg, to=TO, tgt=tgt), on)


class TestHoldChat(unittest.TestCase):
    def setUp(self):
        self.ctx, self.sent = _ctx(), []
        self.ctx.services.mattermost = SimpleNamespace(reply=lambda ch, text, **kw: self.sent.append(text) or "n1")
        p = mock.patch.object(inbox, "mark", lambda *a: None)
        p.start()
        self.addCleanup(p.stop)

    def test_registered_for_chat(self):
        self.assertIn("pause", caps.names("mm"))
        self.assertIn("resume", caps.names("mm"))
        self.assertTrue(any(ln.startswith('- `{"pause": ') for ln in caps.hints("mm").splitlines()))

    def test_pause_then_resume(self):
        r = _hold(self.ctx, "!376 ждём план А", {}, True)
        self.assertEqual(r["hold"], MINE["id"])
        h = hold.active(self.ctx, MINE)
        self.assertEqual((h["why"], h["who"]), ("ждём план А", "anatoly.kabakov"))
        _hold(self.ctx, "!376", {}, False)
        self.assertEqual(hold.active(self.ctx, MINE), {})
        self.assertIn("снял паузу с appware!376 (была: anatoly.kabakov — ждём план А)", self.sent[-1])
        _hold(self.ctx, "!376", {}, False)
        self.assertEqual(self.sent[-1], "на appware!376 паузы нет")

    def test_mr_from_conversation(self):
        _hold(self.ctx, "не трогай пока", {"mr": MINE}, True)
        self.assertEqual(hold.active(self.ctx, MINE)["why"], "не трогай пока")

    def test_not_mine_refused(self):
        r = _hold(self.ctx, "!375", {}, False)
        self.assertIn("refused", r)
        self.assertTrue(self.sent[-1].startswith("не понял, какой мой MR"))

    def test_pause_by_model_block(self):
        """Решение — модель (блок actions), исполнение — код; фраза любая (регэкспов команд нет с 03.12)."""
        for block, why in (('{"pause": "!376 план Б"}', "план Б"), ('{"resume": "!376"}', None)):
            text, acts, broken = A.actions(f'ок\n```json\n{{"actions": [{block}]}}\n```')
            self.assertFalse(broken)
            A.run_actions(self.ctx, TO, "mm", "не трогай пока, жду Тимура", text, acts)
            self.assertEqual(hold.active(self.ctx, MINE).get("why"), why)

    def test_owner_only_by_autonomy(self):
        call = caps.Call(arg="!376", owner=False, to=TO)
        self.assertEqual(caps.can(self.ctx, "resume", call, "mm")[0], "ask")


if __name__ == "__main__":
    unittest.main()


class UnbackedClaim(unittest.TestCase):
    """23.11: «Снял паузу» без действия — ответ помечается."""

    def test_claims(self):
        self.assertTrue(A.unbacked_claim("Снял паузу — задача снова в работе демона."))
        self.assertTrue(A.unbacked_claim("Готово: закрыл тикет ADAS-1"))
        self.assertFalse(A.unbacked_claim("По appware!376 сейчас 4 открытых треда, пауза стоит."))
        self.assertFalse(A.unbacked_claim("Роман снял замечание в треде"))
