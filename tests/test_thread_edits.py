"""Просьбы в треде MR, которые делает оркестратор, а не кодер: переименовать MR (describe.retitle) и поправить
описание моего тикета Jira (shared/ticket_desc). 09.12 tsr!82: демон отдавал их мне — не умел."""

import unittest
from types import SimpleNamespace

from orchestrator.agents.autofix.models import ANSWER, HUMAN, Outcome, Verdict
from orchestrator.agents.autofix.reply import final_reply
from orchestrator.agents.autofix.triage import norm
from orchestrator.core.services.fakes import FakeGitlab, FakeJira

QUIET = SimpleNamespace(info=lambda *a: None, warn=lambda *a: None)
DESC = "Вступление.\r\n\r\n*Важно:* у TLR/TSR нет потребителя.\r\n\r\nh2. Как устроено"


class TestThreadEdits(unittest.TestCase):
    def setUp(self):
        self.gl = FakeGitlab([{"id": "g/p!5", "title": "Draft: старое имя"}])
        self.jira = FakeJira([{"key": "ADAS-1", "description": DESC}])
        self.mine = True
        self.jira.search = lambda jql, limit=20: [{"key": "ADAS-1"}] if self.mine else []
        self.reports = []
        self.settings = {}

    def final(self, item, voice="other"):
        ctx = SimpleNamespace(
            services=SimpleNamespace(gitlab=self.gl, jira=self.jira),
            settings=self.settings,
            log=QUIET,
            ledger=None,
            dry_run=False,
            report=lambda target, text, once="": self.reports.append(text),
        )
        v = norm(item).but(thread={"id": "t1", "last_voice": voice}, n=1)
        mr = dict(self.gl.get_mr("g/p!5"))
        return final_reply(ctx, mr, v, Outcome())

    def test_rename_keeps_draft_and_reports(self):
        verdict, reply, _ = self.final({"verdict": "answer", "mr_title": "Draft: TSR: слои из LocalMap"})
        self.assertEqual(verdict, ANSWER)
        self.assertEqual(self.gl.titles, [("g/p!5", "Draft: TSR: слои из LocalMap")])
        self.assertIn("Переименовал MR", reply)
        self.assertEqual(len(self.reports), 1)  # чужая просьба — notify

    def test_ticket_fragment_replaced_rest_untouched(self):
        item = {
            "verdict": "answer",
            "reply": "Да, формулировка неточная.",
            "jira": {"key": "ADAS-1", "old": "у TLR/TSR нет потребителя.", "new": "у слоёв LocalMap нет потребителя."},
        }
        verdict, reply, _ = self.final(item)
        self.assertEqual(verdict, ANSWER)
        desc = self.jira.description("ADAS-1")
        self.assertIn("*Важно:* у слоёв LocalMap нет потребителя.", desc)
        self.assertTrue(desc.startswith("Вступление.") and desc.endswith("h2. Как устроено"))
        self.assertTrue(reply.startswith("Да, формулировка неточная.") and "Поправил описание ADAS-1" in reply)
        self.assertEqual(self.final(item)[0], ANSWER)  # повтор хода — уже поправлено, не ошибка

    def test_not_my_ticket_goes_to_me(self):
        self.mine = False
        item = {"verdict": "answer", "jira": {"key": "ADAS-1", "old": "нет потребителя", "new": "есть"}}
        verdict, _, v = self.final(item)
        self.assertEqual(verdict, HUMAN)
        self.assertIn("не мой тикет", v.why)
        self.assertIn("нет потребителя", self.jira.description("ADAS-1"))

    def test_fragment_not_found_goes_to_me(self):
        item = {"verdict": "answer", "jira": {"key": "ADAS-1", "old": "такого нет", "new": "x"}}
        verdict, _, v = self.final(item)
        self.assertEqual(verdict, HUMAN)
        self.assertIn("не найден", v.why)

    def test_autonomy_ask_goes_to_me(self):
        self.settings = {"autonomy.mr_title.other": "ask"}
        verdict, _, v = self.final({"verdict": "answer", "mr_title": "новое"})
        self.assertEqual(verdict, HUMAN)
        self.assertFalse(getattr(self.gl, "titles", []))


class TestTicketFromThread(unittest.TestCase):
    """09.12 lmb!202: «заведи задачу и поставь ссылку в описание MR (раздел «Остаётся»)» — демон отдавал мне."""

    def setUp(self):
        import os
        import tempfile

        from orchestrator.core.ledger import Ledger

        self.ledger = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        self.jira = FakeJira([])
        self.made = []

        def create(project, itype, summary, description, **kw):
            self.made.append((summary, description))
            return f"ADAS-{900 + len(self.made)}"

        self.jira.create = create
        self.jira.assign = lambda key, login: None
        self.reports = []
        self.settings = {"autonomy.new_ticket.other": "notify"}

    def run_one(self, item):
        from orchestrator.agents.autofix.describe import open_tickets

        ctx = SimpleNamespace(
            services=SimpleNamespace(jira=self.jira),
            settings=self.settings,
            log=QUIET,
            ledger=self.ledger,
            dry_run=False,
            report=lambda target, text, once="": self.reports.append(text),
        )
        mr = {"id": "g/lmb!202", "web_url": "https://gl/g/lmb/-/merge_requests/202"}
        v = norm(item).but(thread={"id": "t1", "last_voice": "other", "last_note_id": "77"}, n=1)
        (v,) = open_tickets(ctx, mr, [v])
        return ctx, mr, v

    ITEM = {
        "verdict": "answer",
        "reply": "Задачу ещё не создавал: номера пока нет. Условие живёт в LocalMapService.",
        "ticket": {
            "summary": "LMB: поза отстаёт от кадра J3",
            "description": "линии отбрасываются",
            "where": "«Остаётся»",
        },
    }

    def test_ticket_made_linked_in_desc_and_reply(self):
        ctx, mr, v = self.run_one(self.ITEM)
        self.assertEqual(v.verdict, ANSWER)
        self.assertEqual(v.ticket["key"], "ADAS-901")
        self.assertIn("note_77", self.made[0][1])  # источник — ссылка на тред
        self.assertIn("ADAS-901", v.desc)
        self.assertIn("«Остаётся»", v.desc)
        self.assertEqual(len(self.reports), 1)
        verdict, reply, _ = final_reply(ctx, mr, v, Outcome())
        self.assertIn("Завёл задачу [ADAS-901]", reply)
        self.assertNotIn("не создавал", reply)  # фразы модели про задачу — вон, суть остаётся
        self.assertIn("Условие живёт в LocalMapService.", reply)

    def test_repeat_turn_does_not_make_second_ticket(self):
        self.run_one(self.ITEM)
        _, _, v = self.run_one(self.ITEM)
        self.assertEqual((len(self.made), v.ticket["key"]), (1, "ADAS-901"))

    def test_ask_goes_to_me(self):
        self.settings = {"autonomy.new_ticket.other": "ask"}
        _, _, v = self.run_one(self.ITEM)
        self.assertEqual(v.verdict, HUMAN)
        self.assertEqual(self.made, [])
        self.assertEqual(v.desc, "")  # без задачи описание MR не трогаем («указать номер» без номера)


if __name__ == "__main__":
    unittest.main()
