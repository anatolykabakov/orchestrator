"""lessons: уроки задачи → предложения в существующие скиллы → «прими уроки» дописывает в SKILL.md."""

import json
import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.care.tickets import lessons as L
from orchestrator.agents.inbox import mm as MM
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeJira
from orchestrator.services.engines.base import EngineBase


class Eng(EngineBase):
    """Первый ход — предложения, следующие — проверки (по очереди из checks, по умолчанию ok)."""

    def __init__(self, data, checks=()):
        self.data, self.checks, self.prompts = data, list(checks), []

    def run_json(self, prompt, **kw):
        self.prompts.append(prompt)
        if len(self.prompts) == 1:
            return self.data, "ses_l"
        return (self.checks.pop(0) if self.checks else {"verdict": "ok", "why": ""}), "ses_c"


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
        self.jira = FakeJira(
            [{"id": "ADAS-9", "summary": "Анализ", "description": "d", "comments": [{"login": "me", "body": "вывод"}]}]
        )
        os.makedirs(os.path.join(self.skills, "runbook-navigation"))
        os.makedirs(os.path.join(self.skills, "runbook-adcu_soc_sw"))
        for sk in ("runbook-navigation", "runbook-adcu_soc_sw"):
            with open(os.path.join(self.skills, sk, "SKILL.md"), "w") as f:
                f.write(f"---\nname: {sk}\ndescription: {sk}\n---\n- **Lockfile** правит CI.\n")
        self.ps = [
            mock.patch.object(L, "SKILLS", self.skills),
            mock.patch.object(L, "_commit", return_value="abc123"),  # не коммитить в настоящий репо
            mock.patch.object(L, "repo_runbooks", return_value=[]),
        ]
        for p in self.ps:
            p.start()

    def tearDown(self):
        for p in self.ps:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _ctx(self, eng):
        return Context(
            Settings({"workspace": self.tmp}),
            SimpleNamespace(jira=self.jira, opencode=eng),
            self.ledger,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def test_propose_and_accept(self):
        eng = Eng(
            {
                "items": [
                    {
                        "skill": "bag-analysis",
                        "text": "Фаза качания — по взаимному спектру, не по корреляции: знак и "
                        "сдвиг на полпериода неотличимы.",
                        "why": "ADAS-54813",
                    },
                    {"skill": "нет-такого", "text": "что-то длинное достаточно для проверки", "why": ""},
                    {"skill": "bag-analysis", "text": "Уже записано: колебания — band. И ещё что-то", "why": "дубль"},
                ]
            }
        )
        ctx = self._ctx(eng)
        self.assertEqual(L.select(ctx, None), ["ADAS-8", "ADAS-9"])
        with mock.patch.object(L.identity, "login", return_value="me"):
            out = L.lessons_one(ctx, "ADAS-9")
        self.assertEqual(out["items"], 1)
        self.assertIn("`прими уроки ADAS-9`", ctx.reports[-1])
        self.assertIn("приму сам через 24 ч", ctx.reports[-1])
        self.assertNotIn("ADAS-9", L.select(ctx, None))
        self.assertEqual(MM.LESSONS_CMD.match("прими уроки adas-9").group(1), "adas-9")
        self.assertIn("дописал в bag-analysis (1), коммит abc123", L.accept(ctx, "ADAS-9"))
        text = open(os.path.join(self.skills, "bag-analysis", "SKILL.md")).read()
        self.assertIn("## Грабли из задач", text)
        self.assertIn("по взаимному спектру, не по корреляции", text)
        self.assertIn("(ADAS-9)", text)
        self.assertIn("предложений уроков нет", L.accept(ctx, "ADAS-9"))

    def test_route_check_veto_auto(self):
        L.repo_runbooks.return_value = ["runbook-navigation"]
        eng = Eng(
            {
                "items": [
                    {
                        "skill": "runbook-adcu_soc_sw",
                        "text": "adas-spec берётся из git-тега: бамп пина в navigation — после тега.",
                        "why": "x",
                    },
                    {
                        "skill": "runbook-navigation",
                        "text": "Bump пакета — правь conanfile.py и conan.lock синхронно руками.",
                        "why": "y",
                    },
                    {
                        "skill": "bag-analysis",
                        "text": "Поле всегда дефолт — сначала проверь спеку и конверсию, потом значение.",
                        "why": "z",
                    },
                ]
            },
            checks=[{"verdict": "ok", "why": ""}, {"verdict": "contradicts", "why": "«Lockfile правит CI»"}],
        )
        ctx = self._ctx(eng)
        with mock.patch.object(L.identity, "login", return_value="me"):
            out = L.lessons_one(ctx, "ADAS-9")
        self.assertEqual((out["items"], out["rejected"]), (2, 1))
        items = L._load(L._path(ctx, "ADAS-9"))["items"]
        self.assertEqual(items[0]["skill"], "runbook-navigation")  # переехал из adcu: задача трогала navigation
        self.assertEqual(items[0]["moved_from"], "runbook-adcu_soc_sw")
        self.assertIn("не беру", ctx.reports[-1])
        self.assertIn("Lockfile правит CI", ctx.reports[-1])
        # вето одного — остался один; не истекло — не принимается
        m = MM.REJECT_LESSONS_CMD.match("отклони урок ADAS-9 2")
        self.assertEqual((m.group(1), m.group(2)), ("ADAS-9", "2"))
        self.assertIn("отклонил №2; осталось 1", L.reject(ctx, "ADAS-9", 2))
        self.assertEqual(L.auto_accept(ctx), [])
        # окно истекло — принят с коммитом
        p = L._path(ctx, "ADAS-9")
        data = L._load(p)
        data["at"] = 0
        json.dump(data, open(p, "w"))
        self.assertEqual(L.auto_accept(ctx), ["ADAS-9"])
        self.assertIn("(ADAS-9)", open(os.path.join(self.skills, "runbook-navigation", "SKILL.md")).read())
        self.assertIn("коммит abc123", ctx.reports[-1])
        self.assertTrue(MM.REJECT_LESSONS_CMD.match("отклони уроки ADAS-9"))


if __name__ == "__main__":
    unittest.main()
