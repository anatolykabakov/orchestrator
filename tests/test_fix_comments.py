"""fix_comments: вердикты ack/covered/handoff, правка описания MR, честные ответы по fix."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.fix_comments import _norm, _not_done, fix_comments_one, parse_done
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab

DESC = "Шаг 2 контракта. Сделано: convert.cpp заполняет поле horizon_segment. " * 3


class TriageOpencode:
    def __init__(self, items, description=DESC.replace("convert.cpp заполняет", "позже заполнит")):
        self.items, self.description, self.runs = items, description, []

    def run(self, prompt, *, cwd, agent=None, resume="", **_):
        self.runs.append({"prompt": prompt, "agent": agent, "resume": resume})
        if "Описание MR" in prompt and "=== description ===" in prompt:
            return f"=== description ===\n{self.description}\n=== end ===", resume or "ses_t"
        return "=== context ===\nок", resume or "ses_t"

    def run_json(self, prompt, *, cwd, agent=None, resume="", **_):
        self.runs.append({"prompt": prompt, "agent": agent, "resume": resume})
        return {"items": self.items}, resume or "ses_t"

    def session_exists(self, sid, cwd):
        return sid == "ses_t"

    def dump_session(self, *a):
        return ""


def _mr():
    return {
        "id": "g/lmb!150",
        "project": "g/lmb",
        "branch": "fix/ADAS-1",
        "mine": True,
        "title": "Draft: ADAS-1",
        "description": DESC,
        "threads": [
            {"id": "t1", "text": "старая линия уезжает", "last_author": "nik", "path": "a.cpp"},
            {"id": "t2", "text": "не согласен с дизайном", "last_author": "dan", "path": ""},
            {"id": "t3", "text": "convert.cpp нет в диффе", "last_author": "nik", "path": ""},
        ],
    }


class TestVerdicts(unittest.TestCase):
    def test_norm_ack_needs_reply_and_confidence(self):
        self.assertEqual(_norm({"verdict": "ack", "reply": "да, так"})["verdict"], "ack")
        self.assertEqual(_norm({"verdict": "ack", "reply": ""})["verdict"], "handoff")
        self.assertEqual(
            _norm({"verdict": "ack", "reply": "x", "confidence": "low"})["verdict"], "handoff"
        )
        self.assertEqual(_norm({"verdict": "мусор"})["verdict"], "handoff")

    def test_parse_done_report(self):
        rep = parse_done(
            "правил…\n=== done ===\n#1: json: unmet_model → partial\n#2: не сделано — нет поля"
        )
        self.assertEqual(rep[1], "json: unmet_model → partial")
        self.assertTrue(_not_done(rep[2]))
        self.assertFalse(_not_done(rep[1]))
        self.assertEqual(parse_done("без отчёта"), {})


class TestFixCommentsFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="fc_")
        os.makedirs(os.path.join(tmp, "var"))
        self.ledger = Ledger(os.path.join(tmp, "var", "ledger.sqlite3"))
        self.ledger.set_state("opencode.session.ADAS-1", "ses_t")
        self.settings = Settings({"workspace": tmp})

    def test_ack_replies_with_description_note_handoff_silent(self):
        gl = FakeGitlab([_mr()])
        gl.me = lambda: "me"
        oc = TriageOpencode(
            [
                {
                    "id": "t1",
                    "verdict": "ack",
                    "reply": "Да, сегмент в координатах коррекции (a.cpp:10).",
                },
                {"id": "t2", "verdict": "handoff", "why": "спор о дизайне"},
                {
                    "id": "t3",
                    "verdict": "ack",
                    "reply": "Верно, convert.cpp пишет только line.",
                    "desc": "убрать «convert.cpp заполняет поле»",
                },
            ]
        )
        services = SimpleNamespace(opencode=oc, gitlab=gl, git=None, jira=None)
        ctx = Context(self.settings, services, self.ledger, Logger(quiet=True), dry_run=False)
        out = fix_comments_one(ctx, gl.mrs[0])
        self.assertEqual((out["ack"], out["handoff"]), (2, 1))
        replies = {r["thread"]: r["text"] for r in gl.replies}
        self.assertNotIn("t2", replies)  # handoff — в GitLab молчим
        self.assertIn("a.cpp:10", replies["t1"])
        self.assertNotIn("Описание MR поправлено", replies["t1"])
        self.assertIn("Описание MR поправлено: убрать «convert.cpp заполняет поле»", replies["t3"])
        self.assertIn("позже заполнит", gl.descriptions["g/lmb!150"])
        # триаж — продолжение сессии задачи с пометкой про инструменты
        tri = next(r for r in oc.runs if r["agent"] == "orc-triage")
        self.assertEqual(tri["resume"], "ses_t")
        self.assertIn("no longer available", tri["prompt"])

    def test_bad_description_answer_keeps_original_and_no_claim(self):
        gl = FakeGitlab([_mr()])
        gl.me = lambda: "me"
        oc = TriageOpencode(
            [{"id": "t3", "verdict": "ack", "reply": "Верно.", "desc": "поправить"}],
            description="коротко",
        )
        services = SimpleNamespace(opencode=oc, gitlab=gl, git=None, jira=None)
        ctx = Context(self.settings, services, self.ledger, Logger(quiet=True), dry_run=False)
        fix_comments_one(ctx, gl.mrs[0])
        self.assertNotIn("g/lmb!150", gl.descriptions)
        self.assertNotIn("Описание MR поправлено", json.dumps(gl.replies, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
