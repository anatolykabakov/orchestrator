"""lessons: уроки задачи → предложения в существующие скиллы → «прими уроки» дописывает в SKILL.md."""

import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.care import lessons as L
from orchestrator.agents.inbox import mm as MM
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeJira


class Eng:
    def __init__(self, data):
        self.data = data

    def run_json(self, prompt, **kw):
        self.prompt = prompt
        return self.data, "ses_l"


class TestLessons(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.skills = os.path.join(self.tmp, "skills")
        os.makedirs(os.path.join(self.skills, "bag-analysis"))
        with open(os.path.join(self.skills, "bag-analysis", "SKILL.md"), "w") as f:
            f.write("---\nname: bag-analysis\ndescription: разбор бэгов\n---\nУже записано: колебания — band.\n")
        self.ledger = Ledger(os.path.join(self.tmp, "ledger.sqlite3"))
        self.ledger.set_state("analysis_review.ADAS-9", json.dumps({"complete": True}))
        self.ledger.mark("jira_close", "ADAS-8")
        self.jira = FakeJira([{"id": "ADAS-9", "summary": "Анализ", "description": "d",
                               "comments": [{"login": "me", "body": "вывод"}]}])
        self.p = mock.patch.object(L, "SKILLS", self.skills)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ctx(self, eng):
        return Context(Settings({"workspace": self.tmp}), SimpleNamespace(jira=self.jira, opencode=eng), self.ledger,
                       Logger(quiet=True), dry_run=False, run_id="r1")

    def test_propose_and_accept(self):
        eng = Eng({"items": [
            {"skill": "bag-analysis", "text": "Фаза качания — по взаимному спектру, не по корреляции: знак и "
                                              "сдвиг на полпериода неотличимы.", "why": "ADAS-54813"},
            {"skill": "нет-такого", "text": "что-то длинное достаточно для проверки", "why": ""},
            {"skill": "bag-analysis", "text": "Уже записано: колебания — band. И ещё что-то", "why": "дубль"}]})
        ctx = self._ctx(eng)
        self.assertEqual(L.select(ctx, None), ["ADAS-8", "ADAS-9"])
        with mock.patch.object(L.identity, "login", return_value="me"):
            out = L.lessons_one(ctx, "ADAS-9")
        self.assertEqual(out["items"], 1)
        self.assertIn("@qwen прими уроки ADAS-9", ctx.reports[-1])
        self.assertNotIn("ADAS-9", L.select(ctx, None))
        self.assertEqual(MM.LESSONS_CMD.match("прими уроки adas-9").group(1), "adas-9")
        self.assertIn("дописал в bag-analysis (1)", L.accept(ctx, "ADAS-9"))
        text = open(os.path.join(self.skills, "bag-analysis", "SKILL.md")).read()
        self.assertIn("## Грабли из задач", text)
        self.assertIn("по взаимному спектру, не по корреляции", text)
        self.assertIn("(ADAS-9)", text)
        self.assertIn("предложений уроков нет", L.accept(ctx, "ADAS-9"))


if __name__ == "__main__":
    unittest.main()
