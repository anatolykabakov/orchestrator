"""MM-чат: пустой ответ модели — ошибка с повтором, а не заглушка в тред (аудит ponytail 7)."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.tests._stubs import StubEngine
from orchestrator.agents.inbox import mm as MM
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


class TestEmptyAnswer(unittest.TestCase):
    def test_empty_model_answer_raises(self):
        tmp = tempfile.mkdtemp()
        oc = StubEngine(run=lambda prompt, **kw: ("", "ses1"))
        ctx = Context(
            Settings({"chat": {"root": tmp}}),
            SimpleNamespace(engine=oc),
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
        )
        msg = {"post_id": "p1", "root_id": "r1", "channel_id": "c", "text": "@qwen привет"}
        with self.assertRaises(RuntimeError):
            MM.chat_turn(ctx, msg, "вопрос")


if __name__ == "__main__":
    unittest.main()
