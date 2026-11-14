"""task_review: ревью задачи целиком — пробелы с цитатой из тикета → work в MR задачи / к тебе; закрытие ждёт ревью."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.care import close as C
from orchestrator.agents.care import task_review as R
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab, FakeJira

DESC = ("Что сделать:\n* актуализировать существующую доку по appware: параметр менеджер\n"
        "* пошаговый туториал: как объявлять параметры")


def _mr(iid, state, sha="aaa"):
    return {"id": f"a/aw!{iid}", "project": "a/aw", "iid": iid, "state": state, "sha": sha,
            "title": "ADAS-7: туториал", "branch": "orc/ADAS-7", "web_url": f"https://gl/a/aw/-/merge_requests/{iid}"}


class Eng:
    def __init__(self, data):
        self.data, self.prompts = data, []

    def run_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.data, "ses_r"


class TestTaskReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "ledger.sqlite3"))
        self.jira = FakeJira([{"id": "ADAS-7", "title": "Доки appware", "summary": "Доки appware", "description": DESC}])
        self.gl = FakeGitlab([])
        self.gl.diff = lambda mr_id: "+++ src/tutorials/18/main.cpp"
        self.gl.get_mr = lambda mr_id: {"id": mr_id, "mine": True}

    def _ctx(self, eng, **review):
        services = SimpleNamespace(jira=self.jira, gitlab=self.gl, opencode=eng)
        return Context(Settings({"workspace": self.tmp, "task_review": {"enabled": True, **review}}), services,
                       self.ledger, Logger(quiet=True), dry_run=False, run_id="r1")

    def test_verify_drops_gaps_without_ticket_quote(self):
        gaps = [{"quote": "актуализировать существующую доку по appware", "missing": "нет docs", "mr": "a/aw!1"},
                {"quote": "добавить CI-джобу для доков", "missing": "нет CI", "mr": "a/aw!1"},
                {"quote": "пошаговый   туториал: как объявлять", "missing": "нет текста", "mr": "x!9"}]
        out = R.verify(gaps, DESC, {"a/aw!1"})
        self.assertEqual([g["missing"] for g in out], ["нет docs", "нет текста"])
        self.assertEqual(out[1]["mr"], "")  # MR не из открытых моих — к человеку

    def test_gap_with_open_mr_goes_to_work_queue_once_per_sha(self):
        self.gl.ticket_mrs = {"ADAS-7": [_mr(1, "opened")]}
        eng = Eng({"done": False, "summary": "только пример",
                   "gaps": [{"quote": "актуализировать существующую доку по appware", "missing": "нет docs/",
                             "mr": "a/aw!1"}]})
        ctx = self._ctx(eng)
        items = R.select(ctx, None)
        self.assertEqual(len(items), 1)
        out = R.review_one(ctx, items[0])
        self.assertEqual(out["queued"], 1)
        self.assertIn("комментарии не читай", eng.prompts[0])
        self.assertIn("taskreview-ADAS-7", eng.prompts[0])
        rows = self.ledger.work_items()
        self.assertEqual([r["kind"] for r in rows], [R.WORK_KIND])
        self.assertIn("актуализировать", json.loads(rows[0]["payload"])["tasks"][0][1]["task"])
        self.assertIn("доделываю в aw!1", ctx.reports[-1])
        self.assertEqual(R.select(ctx, None), [])  # тот же head — повторно не ревьюим
        self.gl.ticket_mrs["ADAS-7"][0]["sha"] = "bbb"
        self.assertEqual(len(R.select(ctx, None)), 1)  # новый коммит — новое ревью

    def test_close_waits_for_clean_review(self):
        self.gl.ticket_mrs = {"ADAS-7": [_mr(1, "merged")]}
        ctx = self._ctx(Eng({"done": True, "summary": "Добавлены user guide и туториал 18.", "gaps": []}))
        self.assertTrue(C.one(ctx, "ADAS-7")["waiting_review"])  # ревью этого набора ещё не было
        R.review_one(ctx, R.select(ctx, None)[0])
        self.ledger.set_state("task.ADAS-7.plan", json.dumps({"type": "feature", "steps": [{"repo": "a/aw"}]}))
        out = C.one(ctx, "ADAS-7")
        self.assertTrue(out["closed"])
        self.assertIn("Добавлены user guide и туториал 18.", self.jira.commented[-1][1])

    def test_close_blocked_by_review_gaps(self):
        self.gl.ticket_mrs = {"ADAS-7": [_mr(1, "merged")]}
        ctx = self._ctx(Eng({"done": False, "summary": "",
                             "gaps": [{"quote": "пошаговый туториал: как объявлять параметры", "missing": "нет текста"}]}))
        out = R.review_one(ctx, R.select(ctx, None)[0])
        self.assertEqual(out["human"], 1)  # всё смержено — дописать некуда, к тебе
        self.assertIn("❗ к тебе: ревью задачи", ctx.reports[-1])
        self.ledger.set_state("task.ADAS-7.plan", json.dumps({"type": "feature", "steps": [{"repo": "a/aw"}]}))
        self.assertEqual(C.one(ctx, "ADAS-7")["review_gaps"], 1)
        self.assertEqual(self.jira.transitions, [])


if __name__ == "__main__":
    unittest.main()
