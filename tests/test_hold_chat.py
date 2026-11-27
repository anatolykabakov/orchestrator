"""Пауза MR по просьбе в чате (inbox/hold + mm pause/resume): поставить, снять, «паузы нет», чужой MR — отказ,
быстрые команды без хода модели."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents import capabilities as caps
from orchestrator.agents.inbox import hold
from orchestrator.agents.inbox import mm as MM
from orchestrator.tests._mm_patch import patch_mm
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


class TestHoldChat(unittest.TestCase):
    def setUp(self):
        self.ctx, self.sent = _ctx(), []
        for p in (
            patch_mm("_send", lambda ctx, msg, text: self.sent.append(text)),
            patch_mm("_reply", lambda ctx, msg, text: self.sent.append(text) or len(text)),
            mock.patch.object(MM.core, "mark", lambda *a: None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_registered_for_chat(self):
        self.assertIn("pause", caps.names("mm"))
        self.assertIn("resume", caps.names("mm"))
        self.assertTrue(any(ln.startswith('- `{"pause": ') for ln in caps.hints("mm").splitlines()))

    def test_pause_then_resume(self):
        r = MM._take_hold(self.ctx, MSG, "!376 ждём план А", {}, True)
        self.assertEqual(r["hold"], MINE["id"])
        h = hold.active(self.ctx, MINE)
        self.assertEqual((h["why"], h["who"]), ("ждём план А", "anatoly.kabakov"))
        MM._take_hold(self.ctx, MSG, "!376", {}, False)
        self.assertEqual(hold.active(self.ctx, MINE), {})
        self.assertIn("снял паузу с appware!376 (была: anatoly.kabakov — ждём план А)", self.sent[-1])
        MM._take_hold(self.ctx, MSG, "!376", {}, False)
        self.assertEqual(self.sent[-1], "на appware!376 паузы нет")

    def test_mr_from_conversation(self):
        MM._take_hold(self.ctx, MSG, "не трогай пока", {"mr": MINE}, True)
        self.assertEqual(hold.active(self.ctx, MINE)["why"], "не трогай пока")

    def test_not_mine_refused(self):
        r = MM._take_hold(self.ctx, MSG, "!375", {}, False)
        self.assertIn("refused", r)
        self.assertTrue(self.sent[-1].startswith("не понял, какой мой MR"))

    def test_fast_commands_skip_model(self):
        with patch_mm("_turn", side_effect=AssertionError("ход модели не нужен")):
            MM.answer(self.ctx, MSG, "пауза !376 — план Б")
            self.assertEqual(hold.active(self.ctx, MINE)["why"], "план Б")
            MM.answer(self.ctx, MSG, "сними паузу с !376")
            self.assertEqual(hold.active(self.ctx, MINE), {})
            MM.answer(self.ctx, MSG, "поставь !376 на паузу")
            self.assertEqual(hold.active(self.ctx, MINE)["why"], "по просьбе")
            MM.answer(self.ctx, MSG, "сними !376 с паузы")
            self.assertEqual(hold.active(self.ctx, MINE), {})

    def test_owner_only_by_autonomy(self):
        call = caps.Call(arg="!376", owner=False, msg=MSG)
        self.assertEqual(caps.can(self.ctx, "resume", call, "mm")[0], "ask")


if __name__ == "__main__":
    unittest.main()


class UnbackedClaim(unittest.TestCase):
    """23.11: «Снял паузу» без действия — ответ помечается."""

    def test_claims(self):
        from orchestrator.agents.inbox import mm

        self.assertTrue(mm.unbacked_claim("Снял паузу — задача снова в работе демона."))
        self.assertTrue(mm.unbacked_claim("Готово: закрыл тикет ADAS-1"))
        self.assertFalse(mm.unbacked_claim("По appware!376 сейчас 4 открытых треда, пауза стоит."))
        self.assertFalse(mm.unbacked_claim("Роман снял замечание в треде"))
