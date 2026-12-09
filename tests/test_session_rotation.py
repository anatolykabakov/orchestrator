"""Ротация сессии задачи (аудит сессий 21.11): разросшаяся сессия — передача дел и старт новой с карточкой."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.tests._stubs import services
from orchestrator.agents.shared import session as T
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services.engines import opencode as OC
from orchestrator.core.services import units
from orchestrator.core.services.engines.base import EngineBase


class Eng(EngineBase):
    name = "opencode"

    def __init__(self):
        self.runs = []

    def session_exists(self, sid, cwd):
        return True

    def run(self, prompt, **kw):
        self.runs.append((prompt, kw))
        return "=== handoff ===\n- MR !182, коммит deafa31\n- не трогать appware ниже 2.7\n=== end ===", kw.get(
            "resume"
        )

    def dump_session(self, *a):
        return ""


class TestRotation(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.db"))
        self.ctx = Context(
            Settings({"workspace": tempfile.mkdtemp()}),
            services(),
            self.led,
            Logger(quiet=True),
            dry_run=False,
            run_id="r",
        )
        self.key = "opencode.session.ADAS-1"
        self.led.set_state(self.key, "ses_old")

    def test_small_session_is_kept(self):
        # 27.11: порог — 80% окна (210 тыс.), 150 тыс. (бывшая «большая») — ещё рабочая сессия
        for size in (40_000, 150_000):
            self.led.set_state("session.ctx.ses_old", json.dumps({"ctx": size}))
            self.assertEqual(T.task_session(self.ctx, self.key, Eng()), "ses_old")

    def test_big_or_compacted_session_rotates_with_handoff(self):
        self.led.set_state("session.ctx.ses_old", json.dumps({"ctx": 210_000}))
        eng = Eng()
        self.assertEqual(T.task_session(self.ctx, self.key, eng), "")
        self.assertEqual(eng.runs[0][1]["resume"], "ses_old")  # передачу дел пишет старая сессия
        self.assertEqual(self.led.get_state(self.key), "")
        self.assertEqual(self.led.get_state(f"{self.key}#prev"), "ses_old")
        note = T.handoff_note(self.ctx, self.key)
        self.assertIn("ПЕРЕДАЧА ДЕЛ", note)
        self.assertIn("deafa31", note)
        self.led.set_state(self.key, "ses_old2")
        self.led.set_state("session.ctx.ses_old2", json.dumps({"ctx": 10, "compacted": True}))
        self.assertEqual(T.task_session(self.ctx, self.key, Eng()), "")

    def test_peak_over_limit_rotates_even_if_last_step_dropped(self):
        """Бэклог 29.11: пик хода выше порога, последний шаг ниже (обрезка/сжатие внутри хода) — всё равно ротация."""
        step = lambda n: json.dumps(  # noqa: E731
            {
                "type": "step_finish",
                "sessionID": "ses_p",
                "part": {"type": "step-finish", "tokens": {"input": 1000, "cache": {"read": n}}},
            }
        )
        u = OC.usage("\n".join([step(229_000), step(150_000)]))
        self.assertEqual((u["ses_p"]["ctx"], u["ses_p"]["peak"]), (151_000, 230_000))
        OC.USAGE.update(u)
        T._remember_size(self.ctx, "ses_p", Eng())
        self.led.set_state(self.key, "ses_p")
        eng = Eng()
        self.assertEqual(T.task_session(self.ctx, self.key, eng), "")  # ротация: новой сессии нет
        self.assertEqual(eng.runs[0][1]["resume"], "ses_p")

    def test_usage_from_stream_and_marks_reset_after_compaction(self):
        stream = "\n".join(
            [
                json.dumps(
                    {
                        "type": "step_finish",
                        "sessionID": "ses_a",
                        "part": {"type": "step-finish", "tokens": {"input": 1000, "cache": {"read": 60000}}},
                    }
                ),
                json.dumps({"type": "compaction", "sessionID": "ses_a", "part": {"type": "compaction"}}),
            ]
        )
        self.assertEqual(OC.usage(stream), {"ses_a": {"ctx": 61000, "peak": 61000, "compacted": True}})
        OC.USAGE.update(OC.usage(stream))
        self.led.set_state("prompt.sent.ses_a", json.dumps({"n": 1, "k": {"rules": 1}}))
        T._remember_size(self.ctx, "ses_a", Eng())
        self.assertEqual(
            json.loads(self.led.get_state("session.ctx.ses_a")), {"ctx": 61000, "peak": 61000, "compacted": True}
        )
        self.assertEqual(self.led.get_state("prompt.sent.ses_a"), "")


if __name__ == "__main__":
    unittest.main()
