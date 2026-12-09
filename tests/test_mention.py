"""Упоминания меня другими в MM (agents/chat/mention): маршрут → триаж в сессии → ответ / work / к тебе / тишина."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.tests._stubs import gitlab as stub_gitlab
from orchestrator.agents.shared import act, status
from orchestrator.agents.chat import mention as MN
from orchestrator.agents.chat import mm as MM
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.core.services.engines.base import EngineBase

MR = {
    "id": "adas/infra/smoke!33",
    "project": "adas/infra/smoke",
    "branch": "fix/x",
    "title": "sysmetrics sync",
    "web_url": "https://gl/adas/infra/smoke/-/merge_requests/33",
    "mine": True,
    "sha": "abc",
}
MSG = {
    "post_id": "p1",
    "channel_id": "c1",
    "root_id": "r1",
    "author": "daniil",
    "from_other": True,
    "text": "@anatoly.kabakov надо сравнивать последнюю непустую строку",
}


class _Eng(EngineBase):
    def __init__(self, answers):
        self.answers, self.prompts = list(answers), []

    def run_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.answers.pop(0), "sid1"


class TestMention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(tmp, "traces"))
        self.ledger = Ledger(os.path.join(tmp, "l.sqlite3"))
        self.sent = []
        self.mm = SimpleNamespace(
            reply=lambda ch, text, root_id=None: self.sent.append((root_id, text)),
            permalink=lambda pid: f"https://mm/pl/{pid}",
            poll_mentions_of_me=lambda **kw: [dict(MSG, from_other=None)],
            thread=lambda r: [],
        )
        self.gl = stub_gitlab(open_mrs=lambda: [MR])
        self.jira = SimpleNamespace(
            search=lambda jql, limit=30: [{"key": "ADAS-7", "summary": "LMB", "status": "In Progress"}]
        )
        self.reports = []

    def ctx(self, answers, mode="all", dry=False, autonomy=None):
        self.eng = _Eng(answers)
        c = Context(
            Settings(
                {
                    "workspace": os.path.dirname(self.ledger.path),
                    "chat": {"mentions": mode},
                    **({"autonomy": autonomy} if autonomy else {}),
                }
            ),
            SimpleNamespace(engine=self.eng, mattermost=self.mm, gitlab=self.gl, jira=self.jira),
            self.ledger,
            Logger(quiet=True),
            dry_run=dry,
            run_id="r1",
        )
        c.report = lambda target, text, once="": self.reports.append(text)
        return c

    def run_one(self, ctx):
        with (
            mock.patch.object(act, "open_task_session", return_value=("sid0", "")),
            mock.patch.object(act, "save_session"),
        ):
            return MM.handle_one(ctx, MSG)

    def test_catalog_lists_mrs_and_tasks(self):
        from orchestrator.agents.chat import sessions

        text, index = sessions.catalog(self.ctx([]))
        self.assertIn("- mr:adas/infra/smoke!33 — sysmetrics sync (ветка fix/x)", text)
        self.assertIn("- task:ADAS-7 — LMB; [In Progress]", text)
        self.assertEqual(index["mr:adas/infra/smoke!33"]["mr"]["branch"], "fix/x")

    def test_poll_off_and_seen(self):
        self.assertEqual(MN.poll(self.ctx([], mode="off")), [])
        ctx = self.ctx([])
        self.assertEqual([m["post_id"] for m in MN.poll(ctx)], ["p1"])
        self.assertTrue(MN.poll(ctx)[0]["from_other"])
        self.ledger.mark("chat", "p1")
        self.assertEqual(MN.poll(ctx), [])

    def test_already_answered_in_thread_skips_model(self):
        self.mm.me = lambda: SimpleNamespace(username="me")
        self.mm.thread = lambda r: [
            {"post_id": "p1", "at": 1, "author": "daniil", "text": MSG["text"]},
            {"post_id": "p2", "at": 2, "author": "me", "text": "🤖: поправил"},
        ]
        out = self.run_one(self.ctx([]))
        self.assertEqual(out["mention"], "answered")
        self.assertEqual((self.eng.prompts, self.sent), ([], []))
        self.assertTrue(self.ledger.done("chat", "p1"))

    def test_no_help_is_silent(self):
        out = self.run_one(self.ctx([{"help": False, "why": "для сведения"}]))
        self.assertEqual(out["mention"], "skip")
        self.assertEqual((self.sent, self.reports), ([], []))
        self.assertTrue(self.ledger.done("chat", "p1"))
        self.assertEqual(len(self.eng.prompts), 1)  # триаж в сессии не звали

    def test_no_help_on_direct_question_tells_owner(self):
        # 02.12: Елизаров спросил меня прямо («решает ли SteadyNow()?») — маршрут счёл «чужой работой»; молчим в треде,
        # но вопрос не теряем — «к тебе»
        msg = dict(MSG, post_id="p9", text="@anatoly.kabakov а не решается ли всё переходом на SteadyNow()?")
        with (
            mock.patch("orchestrator.core.services.identity.login", return_value="anatoly.kabakov"),
            mock.patch.object(act, "open_task_session", return_value=("sid0", "")),
            mock.patch.object(act, "save_session"),
        ):
            out = MM.handle_one(self.ctx([{"help": False, "why": "чужая работа"}]), msg)
        self.assertEqual(out["mention"], "skip")
        self.assertEqual(self.sent, [])  # в тред — тишина
        self.assertEqual(len(self.reports), 1)
        self.assertIn("❗ к тебе", self.reports[0])
        self.assertIn("вопрос от daniil без ответа (чужая работа)", self.reports[0])

    def test_answer_in_mr_session(self):
        out = self.run_one(
            self.ctx(
                [
                    {"help": True, "session": "mr:adas/infra/smoke!33"},
                    {"verdict": "answer", "reply": "да, там баннер ssh — уже поправлено"},
                ]
            )
        )
        self.assertEqual(out["session"], "opencode.session.mr-adas-infra-smoke-33")
        self.assertEqual(self.sent, [("r1", "да, там баннер ssh — уже поправлено\n\n_(по smoke!33)_")])
        self.assertIn("sysmetrics sync", self.eng.prompts[1])

    def test_fix_queued_in_my_mr(self):
        self.run_one(
            self.ctx(
                [
                    {"help": True, "session": "mr:adas/infra/smoke!33"},
                    {"verdict": "work", "kind": "fix", "task": "сравнивать последнюю непустую строку"},
                ]
            )
        )
        rows = self.ledger.work_items("queued")
        self.assertEqual([r["kind"] for r in rows], [act.WORK_KIND])
        self.assertIn('"branch": "fix/x"', rows[0]["payload"])
        self.assertEqual(self.sent, [])

    def test_fix_without_mr_or_answer_mode_goes_to_me(self):
        self.run_one(
            self.ctx(
                [
                    {"help": True, "session": "task:ADAS-7"},
                    {"verdict": "work", "kind": "fix", "task": "поправь чужой MR", "why": "правка"},
                ]
            )
        )
        self.assertEqual(self.ledger.work_items("queued"), [])
        self.assertTrue(any("❗ к тебе" in r for r in self.reports))

    def test_answer_mode_no_work(self):
        ctx = self.ctx(
            [
                {"help": True, "session": "mr:adas/infra/smoke!33"},
                {"verdict": "work", "kind": "fix", "task": "x", "why": "правка"},
            ],
            mode="answer",
        )
        self.run_one(ctx)
        self.assertEqual(self.ledger.work_items("queued"), [])
        self.assertIn("fix/read/task недоступны", self.eng.prompts[1])
        self.assertTrue(any("❗ к тебе" in r for r in self.reports))

    # --- 09.12: коллега просит завести задачу (и сделать) -------------------------------------------------------------
    TICKET_ALLOWED = {"new_ticket": {"other": "notify"}}

    def _ticket_run(self, do: bool, autonomy=None):
        self.jira.create = mock.Mock(return_value="ADAS-900")
        self.jira.assign = mock.Mock()
        ctx = self.ctx(
            [
                {"help": True, "session": ""},
                {"verdict": "ticket", "task": "lmb падает на пустом топике /localization", "do": do, "why": "просьба"},
                {"summary": "LMB: пустой топик /localization", "description": "падает на пустом топике"},
            ],
            autonomy=autonomy,
        )
        from orchestrator.agents.chat import actions

        with (
            mock.patch.object(actions.identity, "login", return_value="me"),
            mock.patch.object(actions.identity, "jira_url", return_value="https://jira"),
        ):
            return self.run_one(ctx)

    def test_ticket_and_do_queues_task(self):
        """«заведи задачу и сделай» (do=true): тикет на меня + задача по нему, итог — в тред просьбы, строка мне."""
        out = self._ticket_run(True, self.TICKET_ALLOWED)
        self.assertEqual(out["mention"], "ticket+task")
        self.jira.assign.assert_called_once_with("ADAS-900", "me")
        rows = self.ledger.work_items("queued")
        self.assertEqual([(r["kind"], r["key"].split("#")[0]) for r in rows], [(act.TASK_KIND, "ADAS-900")])
        self.assertIn('"post_id": "p1"', rows[0]["payload"])  # итог — по адресу просьбы
        self.assertIn("взял в работу", self.sent[0][1])
        self.assertTrue(any("завёл ADAS-900 и взял в работу" in r for r in self.reports))

    def test_ticket_only_does_not_start_task(self):
        out = self._ticket_run(False, self.TICKET_ALLOWED)
        self.assertEqual(out["mention"], "ticket")
        self.jira.create.assert_called_once()
        self.assertEqual(self.ledger.work_items("queued"), [])
        self.assertNotIn("взял в работу", self.sent[0][1])

    def test_ticket_by_default_goes_to_me(self):
        """Рамка new_ticket по умолчанию для других — ask: тикет не заводим, «❗ к тебе»."""
        self.jira.create = mock.Mock(return_value="ADAS-900")
        self.run_one(
            self.ctx(
                [
                    {"help": True, "session": ""},
                    {"verdict": "ticket", "task": "заведи задачу", "do": True, "why": "просьба"},
                ]
            )
        )
        self.jira.create.assert_not_called()
        self.assertEqual(self.ledger.work_items("queued"), [])
        self.assertTrue(any("❗ к тебе" in r for r in self.reports))

    def test_bad_route_retried_then_marked(self):
        ctx = self.ctx([{"x": 1}] * 3)
        for _ in range(3):
            with self.assertRaises(Exception):
                self.run_one(ctx)
        self.assertTrue(self.ledger.done("chat", "p1"))

    def test_bad_route_gives_up_to_owner(self):
        """27.11 (ревью): после chat_attempts упоминание не пропадает молча — «❗ к тебе» со ссылкой на тред."""
        ctx = self.ctx([{"x": 1}] * 3)
        for _ in range(3):
            with self.assertRaises(Exception):
                self.run_one(ctx)
        self.assertEqual(sum("❗ к тебе" in r and "mm/pl/p1" in r for r in self.reports), 1)

    def test_gitlab_down_is_not_an_attempt(self):
        """27.11 (ревью): сеть лежит — упоминание ждёт её возврата, не помечается после 3 тиков без ответа."""
        self.gl = stub_gitlab(open_mrs=mock.Mock(side_effect=OSError("timed out")))
        ctx = self.ctx([])
        for _ in range(5):
            with self.assertRaises(Exception):
                self.run_one(ctx)
        self.assertFalse(self.ledger.done("chat", "p1"))
        self.assertEqual(self.ledger.get_state("chat.attempts.p1", ""), "")
        self.assertEqual(self.reports, [])

    def test_run_work_replies_with_commit(self):
        ctx = self.ctx([])
        p = {
            "skey": "opencode.session.mr-x",
            "ticket": "",
            "mr": MR,
            "items": [{"n": 1, "task": "последняя строка", "to": status.mm(MSG)}],
        }
        with (
            mock.patch.object(act, "open_task_session", return_value=("sid0", "")),
            mock.patch.object(act, "save_session"),
            mock.patch.object(
                act.land,
                "execute",
                return_value=(
                    {1: {"summary": "сравнение по последней строке.", "result": ""}},
                    {},
                    "33e3dc8",
                    True,
                    "s",
                    False,
                ),
            ),
        ):
            out = act.run_work(ctx, p)
        self.assertTrue(out["done"])
        self.assertEqual(
            self.sent[0][1],
            "Сделал: сравнение по последней строке. Коммит `33e3dc8` в "
            "[smoke!33](https://gl/adas/infra/smoke/-/merge_requests/33).",
        )

    def test_run_work_not_landed_to_me(self):
        ctx = self.ctx([])
        p = {"skey": "k", "ticket": "", "mr": MR, "items": [{"n": 1, "task": "последняя строка", "to": status.mm(MSG)}]}
        with (
            mock.patch.object(act, "open_task_session", return_value=("sid0", "")),
            mock.patch.object(act, "save_session"),
            mock.patch.object(
                act.land, "execute", return_value=({1: {"summary": "s", "result": ""}}, {}, "", False, "s", False)
            ),
        ):
            out = act.run_work(ctx, p)
        self.assertFalse(out["done"])
        # в исходный тред — «не получилось» (20.11: там висело «Взял… отпишусь»), и строка мне
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0][1].startswith("Не получилось: последняя строка — правка не легла"))
        self.assertTrue(any("не легла" in r for r in self.reports))


if __name__ == "__main__":
    unittest.main()
